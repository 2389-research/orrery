# ABOUTME: Turn one lake stream's lines into session records the code-session ingest reads.
# ABOUTME: Claude lines pass through; Codex and pi lines are rewritten into the Claude shape.
"""Ported from meridian's internal/tubes/translate.go (the logic that was reviewed and
live-verified against the lake there). The output is the record shape ingest_meridian
already consumes: {uuid, agent_id, sort_ts, type, kind, raw}, where `raw` is a
Claude-transcript-shaped line (user/assistant message of text, tool_use, tool_result blocks).
Every record carries `_tubes` {agent, s, g, o}, the pointer back to its original lake line.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from datetime import datetime, timezone

from .tubes_lake import Frame

# Claude transcript line types that carry no work (API dumps, snapshots, mode changes).
CLAUDE_NOISE = {"api-request", "api-request-blob", "file-history-snapshot", "queue-operation",
                "attachment", "permission-mode", "mode"}
# Harness-injected Codex user messages (not human prompts).
CODEX_META_PREFIX = ("<environment_context", "<user_instructions", "# AGENTS.md", "<codex_apps",
                     "<permissions", "<turn_aborted")


@dataclass
class StreamInfo:
    agent: str
    session_id: str
    agent_id: str = ""        # non-empty: a subagent/child of session_id
    cwd: str = ""
    provisional: bool = False  # no header seen; the stream stands in as its own session

    def to_json(self) -> str:
        return json.dumps(asdict(self))

    @staticmethod
    def from_json(s: str) -> "StreamInfo":
        return StreamInfo(**json.loads(s))


def _s(m, k) -> str:
    v = m.get(k) if isinstance(m, dict) else None
    return v if isinstance(v, str) else ""


def _num(m, k) -> str:
    v = m.get(k) if isinstance(m, dict) else None
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return str(int(v))
    return v if isinstance(v, str) else ""


def _loads(raw: bytes):
    try:
        m = json.loads(raw)
    except ValueError:
        return None
    return m if isinstance(m, dict) else None


def _pi_parent_id(p: str) -> str:
    """pi records the parent as its session FILE path, '.../<ISO time>_<session id>.jsonl'."""
    if not p:
        return ""
    stem = os.path.splitext(os.path.basename(p))[0]
    return stem.rsplit("_", 1)[-1]


def identify(agent: str, frames: list[Frame]) -> StreamInfo:
    """Which session (and subagent) a stream belongs to, from its lines."""
    info = StreamInfo(agent=agent, session_id="")
    lines = [_loads(f.raw) for f in frames]
    if agent == "claude":
        for m in lines:
            if m is None:
                continue
            info.session_id = info.session_id or _s(m, "sessionId")
            info.cwd = info.cwd or _s(m, "cwd")
            if m.get("isSidechain") is True and not info.agent_id:
                info.agent_id = _s(m, "agentId")
    elif agent == "codex":
        for m in lines:
            if m is None or _s(m, "type") != "session_meta":
                continue
            p = m.get("payload") if isinstance(m.get("payload"), dict) else {}
            info.session_id = _s(p, "id") or _s(p, "session_id")
            info.cwd = _s(p, "cwd")
            # parent_thread_id = a spawned child thread. A fork (forked_from_id) is the user
            # branching a conversation: its own session, not a subagent of the original.
            parent = _s(p, "parent_thread_id")
            if parent and parent != info.session_id:
                info.agent_id, info.session_id = info.session_id, parent
            break
    elif agent == "pi":
        for m in lines:
            if m is None:
                continue
            if _s(m, "recordType"):  # async run stream: its own session
                if _s(m, "runId"):
                    info.session_id = f"pirun-{_s(m, 'runId')}-{_s(m, 'agent')}-{_num(m, 'childIndex')}"
                info.cwd = _s(m, "cwd")
                break
            if _s(m, "type") == "session":
                info.session_id, info.cwd = _s(m, "id"), _s(m, "cwd")
                parent = _pi_parent_id(_s(m, "parentSession"))
                if parent and parent != info.session_id:
                    info.agent_id, info.session_id = info.session_id, parent
                break
    if not info.session_id:
        # The header predates what the lake has for this stream: the stream is the session.
        info.session_id = frames[0].s[:16] if frames else "unknown"
        info.provisional = True
    return info


def missing_header(agent: str, frames: list[Frame]) -> bool:
    """True if these frames continue a stream (first line isn't line 0) with no header."""
    if not frames or frames[0].o == 0:
        return False
    return identify(agent, frames).provisional


def norm_ts(v) -> str:
    """ISO string or epoch (s or ms) -> ISO-8601 UTC with Z; '' if unparseable."""
    # Fixed width (always microseconds): records sort by this string, and isoformat() drops the
    # fraction on a whole second, which would sort "10:00:00Z" after "10:00:00.5Z".
    try:
        if isinstance(v, str) and v:
            dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        elif isinstance(v, (int, float)) and not isinstance(v, bool):
            dt = datetime.fromtimestamp(v / 1000 if v > 1e11 else v, tz=timezone.utc)
        else:
            return ""
        return dt.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    except (ValueError, OverflowError, OSError):   # untrusted input: a garbage time is no time
        return ""


def _blocks_text(v) -> str:
    out = []
    for c in v if isinstance(v, list) else []:
        if isinstance(c, dict) and c.get("type") in ("input_text", "output_text", "text"):
            out.append(_s(c, "text"))
    return "".join(out)


def _text(t: str) -> dict:
    return {"type": "text", "text": t}


def _synthetic_id(prefix: str, session: str, o: int, h: str) -> str:
    # Session + line index + line hash, never the stream id, so the same line logged twice
    # (a duplicated file, a rewritten generation) dedupes by uuid.
    return f"{prefix}-{session}-{o}-{h}"


def _claude_line(role, uid, ts, info: StreamInfo, ptr, content, meta=False) -> dict:
    line = {"type": role, "uuid": uid, "sessionId": info.session_id, "timestamp": ts, "cwd": info.cwd,
            "isSidechain": bool(info.agent_id), "message": {"role": role, "content": content},
            "_tubes": ptr}
    if info.agent_id:
        line["agentId"] = info.agent_id
    if meta:
        line["isMeta"] = True
    return line


def _codex_line(m, info, ptr, h) -> list[dict]:
    if _s(m, "type") != "response_item":
        return []  # session_meta, turn_context, event_msg, token_count: bookkeeping
    p = m.get("payload") if isinstance(m.get("payload"), dict) else {}
    ts = norm_ts(m.get("timestamp"))
    uid = _synthetic_id("cx", info.session_id, ptr["o"], h)
    kind = _s(p, "type")
    if kind == "message":
        role = _s(p, "role")
        if role not in ("user", "assistant"):
            return []  # developer/system instructions
        body = _blocks_text(p.get("content"))
        if not body.strip():
            return []
        meta = role == "user" and body.lstrip(" \n\t").startswith(CODEX_META_PREFIX)
        return [_claude_line(role, uid, ts, info, ptr, [_text(body)], meta)]
    if kind in ("function_call", "custom_tool_call"):
        inp = None
        if isinstance(p.get("arguments"), str):
            try:
                inp = json.loads(p["arguments"])
            except ValueError:
                inp = {"input": p["arguments"]}
        elif isinstance(p.get("input"), str):
            inp = {"input": p["input"]}
        if not isinstance(inp, dict):
            inp = {"input": inp}
        return [_claude_line("assistant", uid, ts, info, ptr, [
            {"type": "tool_use", "id": _s(p, "call_id"), "name": _s(p, "name"), "input": inp}])]
    if kind in ("function_call_output", "custom_tool_call_output"):
        out = p.get("output") if isinstance(p.get("output"), str) else _blocks_text(p.get("output"))
        return [_claude_line("user", uid, ts, info, ptr, [
            {"type": "tool_result", "tool_use_id": _s(p, "call_id"), "content": out}])]
    if kind == "agent_message":
        body = _blocks_text(p.get("content"))
        if not body.strip():
            return []
        return [_claude_line("assistant", uid, ts, info, ptr, [
            _text(f"[agent message {_s(p, 'author')} -> {_s(p, 'recipient')}] {body}")])]
    return []  # reasoning (encrypted), web search calls, ...


def _pi_line(m, info, ptr, h) -> list[dict]:
    if _s(m, "recordType") in ("tool_start", "tool_end"):
        return []  # the same call/result also arrives as message records
    msg = m.get("message") if isinstance(m.get("message"), dict) else None
    if msg is None:
        return []  # session header, model/thinking changes, snapshots
    ts = norm_ts(m.get("timestamp") if m.get("timestamp") is not None else m.get("ts"))
    uid = _s(m, "id") or _synthetic_id("pi", info.session_id, ptr["o"], h)
    role = _s(msg, "role")
    if role == "user":
        body = msg.get("content") if isinstance(msg.get("content"), str) else _blocks_text(msg.get("content"))
        return [_claude_line("user", uid, ts, info, ptr, [_text(body)])] if body.strip() else []
    if role == "assistant":
        blocks = []
        for b in msg.get("content") if isinstance(msg.get("content"), list) else []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "text" and _s(b, "text").strip():
                blocks.append(_text(b["text"]))
            elif b.get("type") == "toolCall":
                blocks.append({"type": "tool_use", "id": _s(b, "id"), "name": _s(b, "name"),
                               "input": b.get("arguments")})
        return [_claude_line("assistant", uid, ts, info, ptr, blocks)] if blocks else []
    if role == "toolResult":
        body = msg.get("content") if isinstance(msg.get("content"), str) else _blocks_text(msg.get("content"))
        return [_claude_line("user", uid, ts, info, ptr, [{
            "type": "tool_result", "tool_use_id": _s(msg, "toolCallId") or _s(m, "toolCallId"),
            "content": body, "is_error": msg.get("isError") is True}])]
    return []


def translate(agent: str, frames: list[Frame], info: StreamInfo) -> list[dict]:
    """One stream's frames (ordered by generation, offset) -> records for the ingest.

    Records have no `seq`; the caller orders all of a session's records and numbers them.
    """
    out: list[dict] = []
    agent_id = info.agent_id or "main"
    last_ts = ""
    for f in frames:
        m = _loads(f.raw)
        ptr = {"agent": agent, "s": f.s, "g": f.g, "o": f.o}
        if m is None:
            out.append({"uuid": None, "agent_id": agent_id, "sort_ts": last_ts or norm_ts(f.t),
                        "type": None, "kind": "parse_error", "raw": f.raw.decode("utf-8", "replace"),
                        "_order": (f.g, f.o)})
            continue
        if agent == "claude":
            if _s(m, "type") in CLAUDE_NOISE:
                continue
            m["_tubes"] = ptr
            emitted = [m]
        elif agent == "codex":
            if _s(m, "type") in ("turn_context", "session_meta"):
                p = m.get("payload") if isinstance(m.get("payload"), dict) else {}
                info.cwd = _s(p, "cwd") or info.cwd
            emitted = _codex_line(m, info, ptr, f.h)
        elif agent == "pi":
            info.cwd = _s(m, "cwd") or info.cwd
            emitted = _pi_line(m, info, ptr, f.h)
        else:
            emitted = []
        for e in emitted:
            ts = norm_ts(e.get("timestamp")) or last_ts or norm_ts(f.t)
            last_ts = ts
            out.append({"uuid": e.get("uuid") or None, "agent_id": agent_id, "sort_ts": ts,
                        "type": e.get("type"), "kind": "transcript", "raw": e,
                        "_order": (f.g, f.o)})
    return out
