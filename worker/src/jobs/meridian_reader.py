# ABOUTME: Read-only client for meridian's pull API — sessions, agent tree, immutable records.
# ABOUTME: stdlib only; `fetch` is injectable so every function is testable without a network.

import hashlib
import re
import json
import urllib.parse
import urllib.request
from typing import Callable


def make_fetch(base_url: str, timeout: float = 30.0) -> Callable:
    """GET `base_url + path` with query params; returns parsed JSON (dict)."""
    if urllib.parse.urlparse(base_url).scheme.lower() not in ("http", "https"):
        # urlopen also serves file:/ftp: — a request-supplied URL must not read local files.
        raise ValueError(f"meridian server_url must be http or https: {base_url!r}")
    base = base_url.rstrip("/")

    def fetch(path: str, params: dict | None = None) -> dict:
        qs = urllib.parse.urlencode({k: v for k, v in (params or {}).items() if v is not None})
        url = f"{base}{path}" + (f"?{qs}" if qs else "")
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    return fetch


def _sk(session_key: str) -> str:
    # session_key contains a slash; it must be a single path segment.
    return urllib.parse.quote(session_key, safe="")


def list_changed_sessions(fetch, cursor: str | None, limit: int = 100, max_pages: int = 10000):
    """Page /v1/sessions?updated_after= until has_more is false.
    Returns (items, next_cursor, has_more); next_cursor is the one to persist."""
    items: list[dict] = []
    for _ in range(max_pages):
        page = fetch("/v1/sessions", {"updated_after": cursor, "limit": limit})
        items.extend(page.get("items") or [])
        nxt = page.get("next_cursor") or cursor
        if not page.get("has_more"):
            return items, nxt, False
        if nxt == cursor:
            # Buggy server: more pages claimed but the cursor never advances. Stop, don't spin.
            return items, nxt, True
        cursor = nxt
    return items, cursor, True


def get_session(fetch, session_key: str) -> dict:
    return fetch(f"/v1/sessions/{_sk(session_key)}", None)


def get_agents(fetch, session_key: str) -> list[dict]:
    """Agent tree, main first."""
    return list(fetch(f"/v1/sessions/{_sk(session_key)}/agents", None).get("items") or [])


def get_records(fetch, session_key: str) -> list[dict]:
    """All records of a session from the start, deduped by uuid, inherited dropped."""
    path = f"/v1/sessions/{_sk(session_key)}/records"
    out, seen, token, seen_tokens = [], set(), None, set()
    while True:
        page = fetch(path, {"page_token": token} if token else None)
        for r in page.get("items") or []:
            if r.get("inherited"):
                continue
            u = r.get("uuid")
            if u is not None:
                if u in seen:
                    continue
                seen.add(u)
            out.append(r)
        token = page.get("next_page_token")
        if not token:
            return out
        if token in seen_tokens:
            # A buggy server. A partial list would be stored, the revision marked processed and
            # the cursor advanced, silently dropping records — refuse so the session retries.
            raise RuntimeError(f"meridian get_records: page token repeated for {session_key} "
                               "— partial result refused")
        seen_tokens.add(token)


def _blocks_text(role: str, content) -> list[str]:
    if isinstance(content, str):
        return [f"[{role}] {content.strip()}"] if content.strip() else []
    parts = []
    for b in content if isinstance(content, list) else []:
        if not isinstance(b, dict):
            continue
        t = b.get("type")
        if t == "text" and (b.get("text") or "").strip():
            parts.append(f"[{role}] {b['text'].strip()}")
        elif t == "tool_use":
            nm = (b.get("name") or "").split("__")[-1]
            inp = b.get("input")
            parts.append(f"[tool:{nm}] {json.dumps(inp)[:300] if inp is not None else ''}")
        elif t == "tool_result":
            c = b.get("content")
            txt = c if isinstance(c, str) else "".join(
                x.get("text", "") for x in c if isinstance(x, dict)) if isinstance(c, list) else ""
            parts.append(f"[result] {(txt or '')[:400]}")
    return parts


def _record_text(rec: dict) -> str:
    """Readable text of one record from its `raw` transcript line (fallback: `content`)."""
    if rec.get("kind") == "parse_error":
        return ""  # a line meridian stored as-is because it wasn't JSON: not readable work
    raw = rec.get("raw")
    if isinstance(raw, dict) and raw.get("isMeta"):
        return ""  # harness-injected context (Claude meta lines, Codex environment_context), not work
    if isinstance(raw, dict):
        msg = raw.get("message")
        if isinstance(msg, dict):
            role = msg.get("role") or raw.get("type") or rec.get("type") or "msg"
            parts = _blocks_text(role, msg.get("content"))
            if parts:
                return "\n".join(parts)
    elif isinstance(raw, str) and raw.strip():
        return raw.strip()
    c = rec.get("content")
    return f"[{rec.get('type') or 'msg'}] {c.strip()}" if isinstance(c, str) and c.strip() else ""


def _depth(aid: str, by_agent: dict) -> int:
    """spawn_depth if meridian supplies it; the contract currently doesn't, so derive it
    from the parent_agent_id chain (main = 0)."""
    meta = by_agent.get(aid) or {}
    if meta.get("spawn_depth") is not None:
        return meta["spawn_depth"]
    depth, seen = 0, {aid}
    parent = meta.get("parent_agent_id")
    while parent and parent not in seen:
        seen.add(parent)
        depth += 1
        parent = (by_agent.get(parent) or {}).get("parent_agent_id")
    return depth


def iter_agent_segments(records: list[dict], agents: list[dict], target_chars: int = 3000) -> list[dict]:
    """Per-agent ordered segments: group records by agent, order chronologically, then cut
    contiguous runs of ~target_chars (as ccvault_reader.iter_segments does). Boundaries may
    shift between runs; memoization keys on content_hash, so that is cheap."""
    by_agent = {a["agent_id"]: a for a in agents}
    streams: dict[str, list[dict]] = {}
    for r in records:
        streams.setdefault(r.get("agent_id") or "main", []).append(r)

    order = [a["agent_id"] for a in agents] + [k for k in streams if k not in by_agent]
    segments = []
    for aid in order:
        recs = streams.get(aid)
        if not recs:
            continue
        recs = sorted(recs, key=lambda r: (r.get("sort_ts") or r.get("timestamp") or "", r.get("seq") or 0))
        meta = by_agent.get(aid, {})
        texts = [t for t in (_record_text(r) for r in recs) if t]
        runs, cur, size = [], [], 0
        for t in texts:
            cur.append(t)
            size += len(t)
            if size >= target_chars:
                runs.append(cur)
                cur, size = [], 0
        if cur:
            runs.append(cur)
        for seq, run in enumerate(runs):
            text = "\n\n".join(run)
            segments.append({
                "agent_id": aid,
                "agent_type": meta.get("agent_type"),
                "parent_tool_use_id": meta.get("parent_tool_use_id"),
                "spawn_depth": _depth(aid, by_agent),
                "seq": seq,
                "text": text,
                "content_hash": hashlib.sha256(text.encode()).hexdigest(),
            })
    return segments


# --- Task-level units (experiment: segmentation="task") ----------------------------------------
# One unit per human-prompted TASK of a root agent (prompt -> work until the next prompt), instead
# of a fixed ~3k-char run. Throwaway prompts ("yes", "continue") fold into the task before them;
# a task over `phase_chars` splits into ordered phases; a tiny task gets an extractive summary
# (prompt + final reply, no model call). Subagents LINKED to a parent are not units: the parent's
# own records already carry the spawn brief and the returned result, and the full transcript stays
# in meridian for drill-down. Unlinked agents (no resolvable parent) are roots and get units.

_THROWAWAY = re.compile(
    r"^\s*(y|yes|yep|yeah|ok|okay|k|sure|go|go ahead|continue|proceed|do it|sounds good|lgtm|"
    r"please do|yes please|ok go|ok do it|yes go ahead|sure go ahead|great|thanks|thank you|\d)[.!?, ]*$",
    re.I)
_NOT_PROMPT_PREFIX = ("<command-", "<local-command", "<task-notification", "<system-reminder",
                      "<environment_context", "<user_instructions", "Caveat:",
                      # Claude Code's own notice when the user hits Esc: not a new task
                      "[Request interrupted by user")


def _prompt_text(rec: dict) -> str | None:
    """The human prompt text if this record is a human prompt, else None."""
    raw = rec.get("raw")
    if not isinstance(raw, dict) or raw.get("type") != "user" or raw.get("isMeta") \
            or raw.get("isCompactSummary"):
        return None
    msg = raw.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    if isinstance(content, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            return None
        content = " ".join(b.get("text", "") for b in content
                           if isinstance(b, dict) and b.get("type") == "text")
    if not isinstance(content, str) or not content.strip():
        return None
    if content.lstrip().startswith(_NOT_PROMPT_PREFIX):
        return None
    return content.strip()


def _created_at_fmt(ts) -> str | None:
    """ISO-8601 -> 'YYYY-MM-DD HH:MM:SS' (UTC), the format of documents.created_at, so a
    metadata `occurred_at` compares correctly as text in slice filters."""
    if not ts:
        return None
    from datetime import datetime, timezone
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _last_reply(recs: list[dict]) -> str:
    for r in reversed(recs):
        raw = r.get("raw")
        msg = raw.get("message") if isinstance(raw, dict) else None
        if isinstance(raw, dict) and raw.get("type") == "assistant" and isinstance(msg, dict):
            c = msg.get("content")
            texts = [b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text"] \
                if isinstance(c, list) else [c] if isinstance(c, str) else []
            t = " ".join(x for x in texts if x).strip()
            if t:
                return t
    return ""


def _clip(s: str, n: int) -> str:
    s = " ".join((s or "").split())
    return s if len(s) <= n else s[:n] + "…"


def iter_task_units(records: list[dict], agents: list[dict], linked: set | None = None,
                    phase_chars: int = 12000, tiny_chars: int = 2500) -> list[dict]:
    """Task/phase units for every ROOT agent (not in `linked`). Same keys as
    iter_agent_segments (agent_id, agent_type, parent_tool_use_id, spawn_depth, seq, text,
    content_hash) plus task, phase, prompt, occurred_at, ended_at, extractive."""
    linked = linked or set()
    by_agent = {a["agent_id"]: a for a in agents}
    streams: dict[str, list[dict]] = {}
    for r in records:
        streams.setdefault(r.get("agent_id") or "main", []).append(r)
    order = [a["agent_id"] for a in agents] + [k for k in streams if k not in by_agent]

    units = []
    for aid in order:
        recs = streams.get(aid)
        if not recs or aid in linked:
            continue
        recs = sorted(recs, key=lambda r: (r.get("sort_ts") or r.get("timestamp") or "", r.get("seq") or 0))
        meta = by_agent.get(aid, {})

        tasks: list[dict] = []
        for r in recs:
            p = _prompt_text(r)
            if p is not None and not (tasks and _THROWAWAY.match(p)):
                tasks.append({"prompt": p, "recs": [r]})
            elif tasks:
                tasks[-1]["recs"].append(r)
            else:
                tasks.append({"prompt": None, "recs": [r]})  # preamble before any prompt

        seq = 0
        for ti, t in enumerate(tasks):
            pieces = [(r, _record_text(r)) for r in t["recs"]]
            pieces = [(r, x) for r, x in pieces if x]
            # One record bigger than a phase (a long assistant message) is split into
            # phase-sized fragments, so nothing falls past the summarizer's input cap.
            # Fragments are a little under a phase so a short neighbour (the prompt) still fits.
            frag = max(phase_chars - 1000, phase_chars // 2)
            pieces = [(r, x[i:i + frag]) for r, x in pieces for i in range(0, len(x), frag)]
            if not pieces:
                continue
            phases, cur, size = [], [], 0
            for r, x in pieces:
                if cur and size + len(x) > phase_chars:
                    phases.append(cur)
                    cur, size = [], 0
                cur.append((r, x))
                size += len(x)
            if cur:
                phases.append(cur)
            total = sum(len(x) for _, x in pieces)
            for pi, ph in enumerate(phases):
                text = "\n\n".join(x for _, x in ph)
                ts = [r.get("sort_ts") or r.get("timestamp") for r, _ in ph]
                ts = [x for x in ts if x]
                extractive = None
                if total < tiny_chars and len(phases) == 1:
                    reply = _last_reply(t["recs"])
                    extractive = (f"Asked: {_clip(t['prompt'] or '(no prompt)', 400)}\n"
                                  f"Agent: {_clip(reply, 600)}" if reply else
                                  f"Asked: {_clip(t['prompt'] or '(no prompt)', 400)}")
                units.append({
                    "agent_id": aid,
                    "agent_type": meta.get("agent_type"),
                    "parent_tool_use_id": meta.get("parent_tool_use_id"),
                    "spawn_depth": _depth(aid, by_agent),
                    "seq": seq, "task": ti, "phase": pi,
                    "prompt": t["prompt"],
                    "occurred_at": _created_at_fmt(ts[0]) if ts else None,
                    "occurred_ts": ts[0] if ts else None,   # full precision (ordering); not stored
                    "ended_at": _created_at_fmt(ts[-1]) if ts else None,
                    "text": text,
                    "extractive": extractive,
                    # The prompt frames the summary, so it is part of what a reused summary
                    # must match (two tasks with an identical later phase are not the same unit).
                    "content_hash": hashlib.sha256(((t["prompt"] or "") + "\x00" + text).encode()).hexdigest(),
                })
                seq += 1
    return units
