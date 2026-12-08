# ABOUTME: Ingest meridian agent sessions (pull API) into the "Code Sessions" noosphere (agent_report).
# ABOUTME: Each session -> group(session rollup) > group per agent (subagent-aware) > leaf per segment.
# ABOUTME: Backfill on first sight; memoized incremental re-derive on a revision bump (only new/changed
# ABOUTME: segments re-summarize). Per-session atomic with its meridian_sessions/segments rows.

import asyncio
import hashlib
from datetime import datetime, timezone
import json
import os
import uuid

from orrery_relay import Relay
from ..classifier import classify_document
from ..config import get_settings
from ..db import get_connection, mark_graph_dirty
from ..summarization_relay import build_summarization_relay
from ..model_route import resolve_model
from ..summarization_route import resolve_summarization
from .meridian_reader import (
    make_fetch, list_changed_sessions, get_session, get_agents, get_records, iter_agent_segments,
    iter_task_units, _created_at_fmt, _clip,
)
from .upsert_document import _recount_collection
from .work_unit import resolve_work_units
from ..llm_concurrency import bounded_gather, llm_concurrency
from .session_featurizer import summarize_segment, summarize_rollup, write_doc, upsert_domain

SESSION_CONTENT_TYPE = "session_intent"
_UNCLASSIFIED_DOMAIN = "unclassified/needs-review"


def _session_title(session_key: str, session: dict) -> str:
    sid = session_key.rsplit("/", 1)[-1]
    base = os.path.basename((session.get("cwd") or "").rstrip("/"))
    t = f"Session {sid[:8]} — {base}" if base else f"Session {sid[:8]}"
    return t


def _agent_title(root: str, agent: dict) -> str:
    # FULL agent_id: titles are the parent_path linkage key, so they must be collision-free.
    if agent["agent_id"] == "main":
        return f"{root} · main"
    return f"{root} · {agent.get('agent_type') or 'agent'} {agent['agent_id']}"


def _tool_use_owner(records: list[dict]) -> dict:
    """tool_use id -> agent_id that issued it (to resolve a spawn link from parent_tool_use_id)."""
    owners = {}
    for r in records:
        raw = r.get("raw")
        msg = raw.get("message") if isinstance(raw, dict) else None
        content = msg.get("content") if isinstance(msg, dict) else None
        for b in content if isinstance(content, list) else []:
            if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("id"):
                owners.setdefault(b["id"], r.get("agent_id") or "main")
    return owners


def _resolve_parents(agents: list[dict], records: list[dict]) -> dict:
    """agent_id -> parent agent_id, or None when it hangs from the session root. Subagents whose
    parent can't be resolved map to None too; callers flag them (never guess)."""
    ids = {a["agent_id"] for a in agents}
    owners = _tool_use_owner(records)
    parents = {}
    for a in agents:
        aid = a["agent_id"]
        if aid == "main":
            parents[aid] = None
            continue
        p = a.get("parent_agent_id")
        if not p and a.get("parent_tool_use_id"):
            p = owners.get(a["parent_tool_use_id"])
        parents[aid] = p if p in ids and p != aid else None
    # break cycles: an agent whose ancestry loops is unresolved
    for aid in list(parents):
        seen, cur = {aid}, parents[aid]
        while cur:
            if cur in seen:
                parents[aid] = None
                break
            seen.add(cur)
            cur = parents.get(cur)
    return parents


def _units(agents, records, segmentation: str = "segment") -> list[dict]:
    """The leaf units of a session. "segment" (default): fixed ~3k-char runs per agent.
    "task" (experiment): one unit per human-prompted task of each root agent, big tasks split
    into phases, linked subagents folded into their parent (see iter_task_units)."""
    if segmentation == "task":
        parents = _resolve_parents(agents, records)
        linked = {aid for aid, p in parents.items() if p is not None}
        return [u for u in iter_task_units(records, agents, linked) if u["text"].strip()]
    return [s for s in iter_agent_segments(records, agents) if s["text"].strip()]


async def _summarize_unit(relay, model, ctx: str, seg: dict) -> str:
    """Extractive units (tiny tasks) skip the model; task units add their prompt to the context."""
    if seg.get("extractive"):
        return seg["extractive"]
    if seg.get("prompt"):
        ctx = f"{ctx}\nThe human's prompt for this task: {_clip(seg['prompt'], 1200)}"
    return await summarize_segment(relay, model, ctx, seg["text"])


def _leaf_title(agent_title: str, seg: dict, phases_per_task: dict) -> str:
    if "task" not in seg:
        return f"{agent_title} · part {seg['seq'] + 1}"
    t = f"{agent_title} · task {seg['task'] + 1}"
    if phases_per_task.get((seg["agent_id"], seg["task"]), 1) > 1:
        t += f" · phase {seg['phase'] + 1}"
    return t


def _leaf_meta(seg: dict, spawned: dict | None = None) -> dict | None:
    """Task leaves only. `subagents` names the sub-agents this task spawned (see _subagents)."""
    if "task" not in seg:
        return None
    return {"agent_id": seg["agent_id"], "task": seg["task"], "phase": seg["phase"],
            "prompt": _clip(seg.get("prompt") or "", 500) or None,
            "occurred_at": seg.get("occurred_at"), "ended_at": seg.get("ended_at"),
            "unit": "extractive" if seg.get("extractive") else "summary",
            "subagents": (spawned or {}).get((seg["agent_id"], seg["task"])) or None}


MAX_LISTED_SUBAGENTS = 200


def _ts_key(ts):
    """Order timestamps at full precision whatever their format (ISO with Z and fractions,
    or the stored "YYYY-MM-DD HH:MM:SS"); None sorts first."""
    if not ts:
        return datetime.min.replace(tzinfo=timezone.utc)
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00").replace(" ", "T"))
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _subagents(agents: list[dict], records: list[dict], segments: list[dict]) -> tuple[list[dict], dict]:
    """Every sub-agent in the session: what spawned it and when, from what the ingest already
    has (no model calls). Returns (list for the session metadata, {(agent_id, task): [ids]}
    for the task leaves that spawned them).

    The spawning task is the task of the agent that issued the spawn call (a Claude Task
    tool_use, via parent_tool_use_id) at that call's time; for sub-agents reported without a
    spawn call (pi, Codex), the parent agent's task running when the sub-agent started.
    A sub-agent of a sub-agent gets no task (linked sub-agents have no task units of their
    own); in segment mode nothing has a task. `task` is 0-based (leaf titles say task N+1)."""
    parents = _resolve_parents(agents, records)
    spans: dict[str, list] = {}
    spawn_at: dict[str, tuple] = {}
    for r in records:
        aid, ts = r.get("agent_id") or "main", r.get("sort_ts") or r.get("timestamp")
        if ts:
            sp = spans.setdefault(aid, [ts, ts])
            if _ts_key(ts) < _ts_key(sp[0]):
                sp[0] = ts
            if _ts_key(ts) > _ts_key(sp[1]):
                sp[1] = ts
        raw = r.get("raw")
        msg = raw.get("message") if isinstance(raw, dict) else None
        for b in msg.get("content") if isinstance(msg, dict) and isinstance(msg.get("content"), list) else []:
            if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("id"):
                spawn_at.setdefault(b["id"], (aid, ts))
    tasks: dict[str, list] = {}
    for seg in segments:
        start = seg.get("occurred_ts") or seg.get("occurred_at")
        if "task" in seg and start:
            tasks.setdefault(seg["agent_id"], []).append((_ts_key(start), seg["task"]))

    def task_at(agent, ts):
        best = None
        if ts:
            for start, task in sorted(tasks.get(agent) or []):
                if start <= _ts_key(ts):
                    best = task
        return best

    def depth(aid):
        d, cur, seen = 0, parents.get(aid), {aid}
        while cur and cur not in seen:
            seen.add(cur)
            d += 1
            cur = parents.get(cur)
        return d

    by_id: dict[str, dict] = {}
    for a in agents:
        if a.get("agent_id") and a["agent_id"] != "main":
            by_id.setdefault(a["agent_id"], a)
    for aid in spans:                         # agents seen only in records
        if aid != "main":
            by_id.setdefault(aid, {"agent_id": aid})
    out, spawned = [], {}
    for aid, a in by_id.items():
        span = spans.get(aid)
        by, at = spawn_at.get(a.get("parent_tool_use_id") or "", (None, None))
        by = by or parents.get(aid)
        at = at or (span[0] if span else None)
        task = task_at(by, at) if by else None
        desc = a.get("description")
        out.append({"agent_id": aid, "agent_type": a.get("agent_type"),
                    "description": _clip(desc, 200) if isinstance(desc, str) else desc,
                    "parent_agent_id": parents.get(aid), "spawn_depth": depth(aid), "task": task,
                    "started_at": _created_at_fmt(span[0]) if span else None,
                    "ended_at": _created_at_fmt(span[1]) if span else None,
                    "_start": span[0] if span else None})
        if by and task is not None:
            spawned.setdefault((by, task), []).append(aid)
    # earliest first; never-started agents last (the metadata keeps the earliest 200)
    out.sort(key=lambda x: (x["_start"] is None, _ts_key(x["_start"]), x["agent_id"]))
    for x in out:
        del x["_start"]
    return out, {k: sorted(v) for k, v in spawned.items()}


def _phases_per_task(segments) -> dict:
    out: dict = {}
    for s in segments:
        if "task" in s:
            k = (s["agent_id"], s["task"])
            out[k] = out.get(k, 0) + 1
    return out


def _children_hash(summaries: list[str]) -> str:
    return hashlib.sha256(json.dumps(summaries).encode()).hexdigest()


async def _rollup(relay, model, ctx, summaries, cache: dict) -> str:
    """Rollup memoized (within a pass) by the hash of its ordered child summaries. The memo holds
    the in-flight call, so identical rollups running concurrently still cost one call."""
    h = _children_hash(summaries)
    if h not in cache:
        cache[h] = asyncio.ensure_future(summarize_rollup(relay, model, ctx, summaries))
    return await cache[h]


def _layout(agents, records, segments, title):
    """agent_by_id, parents, titles, depth-fn for the agents that own segments (+ ancestors)."""
    parents = _resolve_parents(agents, records)
    agent_by_id = {a["agent_id"]: a for a in agents}
    for seg in segments:
        agent_by_id.setdefault(seg["agent_id"], {"agent_id": seg["agent_id"], "agent_type": seg["agent_type"],
                                                 "parent_tool_use_id": seg["parent_tool_use_id"]})
        parents.setdefault(seg["agent_id"], None)
    depth = {s["agent_id"]: s["spawn_depth"] for s in segments}
    titles = {aid: _agent_title(title, a) for aid, a in agent_by_id.items()}

    def _depth(aid):
        d, cur, seen = 0, parents.get(aid), {aid}
        while cur and cur not in seen:
            seen.add(cur)
            d += 1
            cur = parents.get(cur)
        return depth.get(aid, d)

    return agent_by_id, parents, titles, _depth


def _agent_meta(a, aid, parent_id, depth, work_unit=None):
    meta = {"agent_id": aid, "agent_type": a.get("agent_type"), "description": a.get("description"),
            "parent_tool_use_id": a.get("parent_tool_use_id"), "spawn_depth": depth,
            "workflow_id": a.get("workflow_id"), "relation": a.get("relation"),
            "rollup": a.get("rollup"), "work_unit": work_unit}
    if aid != "main" and parent_id is None:
        meta["parent_unresolved"] = True
    return meta


def _session_meta(session_key, session, pr_links, children_hash, work_unit=None, subagents=None):
    subagents = subagents or []
    return {"subagents": subagents[:MAX_LISTED_SUBAGENTS], "subagent_count": len(subagents),
            "session_key": session_key, "contributor": session.get("contributor"),
            "occurred_at": _created_at_fmt(session.get("started_at")),
            "cwd": session.get("cwd"), "git_branch": session.get("git_branch"),
            "lifecycle": session.get("lifecycle"), "started_at": session.get("started_at"),
            "last_activity_at": session.get("last_activity_at"), "pr_links": pr_links,
            "rollup": session.get("rollup"), "children_hash": children_hash,
            "work_unit": work_unit}


def _set_doc_content(conn, doc_id, content, metadata):
    """Update a group doc in place (content + its single chunk + metadata)."""
    conn.execute("UPDATE documents SET content=?, content_hash=?, metadata=? WHERE id=?",
                 (content, hashlib.sha256(content.encode()).hexdigest(), json.dumps(metadata), doc_id))
    conn.execute("UPDATE chunks SET text=?, length=? WHERE document_id=? AND chunk_index=0",
                 (content, len(content), doc_id))


def _invalidate_doc(conn, doc_id):
    conn.execute("UPDATE documents SET invalid_at = CURRENT_TIMESTAMP WHERE id=? AND invalid_at IS NULL",
                 (doc_id,))


async def _rederive_session(conn, relay, sum_model, fetch, collection_id, session_key, session,
                            revision, known, classify_model=None, taxonomy=None, sum_relay=None,
                            segmentation: str = "segment", *, classify_relay) -> str:
    """Memoized incremental update. LLM calls happen first (nothing written until they all
    succeed); then one transaction applies leaf/group changes and bumps last_revision."""
    agents = get_agents(fetch, session_key)
    records = get_records(fetch, session_key)
    segments = _units(agents, records, segmentation)
    title = _session_title(session_key, session)
    ctx = f"Session project: {session.get('cwd') or '(unknown)'}"
    group_id = known[1]

    stored = {(r[0], r[1]): {"hash": r[2], "summary": r[3], "leaf": r[4]} for r in conn.execute(
        "SELECT agent_id, seq, segment_hash, summary, leaf_doc_id FROM meridian_segments "
        "WHERE session_key=?", (session_key,))}
    by_hash = {v["hash"]: v["summary"] for v in stored.values() if v["summary"]}

    # New or changed sections (one per distinct text; same text elsewhere in this session is
    # reused) are independent, so they are summarized up to the target's concurrency at once.
    srelay = sum_relay or relay
    limit = llm_concurrency(srelay)
    todo: dict[str, dict] = {}
    for seg in segments:
        old = stored.get((seg["agent_id"], seg["seq"]))
        if not (old and old["hash"] == seg["content_hash"]) and seg["content_hash"] not in by_hash:
            todo.setdefault(seg["content_hash"], seg)
    fresh = await bounded_gather([lambda seg=seg: _summarize_unit(srelay, sum_model, ctx, seg)
                                  for seg in todo.values()], limit)
    for h, summ in zip(todo, fresh):
        if not summ:
            print(f"[ingest_meridian] session {session_key}: empty segment summary, will retry", flush=True)
            return "retry"
        by_hash[h] = summ

    plan = []  # (seg, summary, action) action: reuse | replace | new
    for seg in segments:
        old = stored.get((seg["agent_id"], seg["seq"]))
        if old and old["hash"] == seg["content_hash"]:
            plan.append((seg, old["summary"], "reuse"))
        else:
            plan.append((seg, by_hash[seg["content_hash"]], "replace" if old else "new"))

    by_agent: dict[str, list] = {}
    for seg, summ, _ in plan:
        by_agent.setdefault(seg["agent_id"], []).append(summ)
    all_summaries = [summ for _, summ, _ in plan]
    rollup_ctx = f"{ctx}\nStarted: {session.get('started_at')}"

    agent_by_id, parents, titles, _depth = _layout(agents, records, segments, title)
    cache: dict = {}

    def _existing_agent_doc(aid):
        return conn.execute(
            "SELECT d.id, d.content, d.metadata FROM documents d JOIN document_collections dc "
            "ON dc.document_id = d.id WHERE d.source_path=? AND dc.role='group' AND d.invalid_at IS NULL "
            "AND json_extract(d.metadata,'$.agent_id')=?", (f"meridian:{session_key}", aid)).fetchone()

    async def _group_content(existing, summaries, fallback):
        h = _children_hash(summaries)
        if existing:
            em = json.loads(existing[2]) if existing[2] else {}
            if em.get("children_hash") == h and existing[1]:
                return existing[1], h
        if not summaries:
            return fallback, h
        r = await _rollup(sum_relay or relay, sum_model, rollup_ctx, summaries, cache)
        return r, h

    sess_row = conn.execute("SELECT content, metadata FROM documents WHERE id=?", (group_id,)).fetchone()
    session_rollup, sess_hash = await _group_content(
        (group_id, sess_row[0], sess_row[1]) if sess_row else None, all_summaries, "(no recorded activity)")
    if not session_rollup:
        return "retry"
    agent_content = {}
    aids = list(by_agent_or_ancestors(by_agent, parents))
    existing = {aid: _existing_agent_doc(aid) for aid in aids}
    contents = await bounded_gather([
        lambda aid=aid: _group_content(existing[aid], by_agent.get(aid, []),
                                       agent_by_id[aid].get("description") or "(no recorded activity)")
        for aid in aids], limit)
    for aid, (c, h) in zip(aids, contents):
        if not c:
            return "retry"
        agent_content[aid] = (c, h, existing[aid])

    dom_row = conn.execute("SELECT domain_path FROM document_domains WHERE document_id=? AND is_primary=1",
                           (group_id,)).fetchone()
    old_dom = dom_row[0] if dom_row else _UNCLASSIFIED_DOMAIN
    dom = old_dom
    source_path = f"meridian:{session_key}"
    # Settled: reclassify ONCE on the current rollup (backfill's classification was often early).
    final_row = conn.execute("SELECT classified_final FROM meridian_sessions WHERE session_key=?",
                             (session_key,)).fetchone()
    reclassified = session.get("lifecycle") == "ended" and final_row is not None and not final_row[0]
    if reclassified:
        tax = taxonomy if taxonomy is not None else []
        cls = await classify_document(relay=classify_relay, title=title, excerpt=session_rollup[:4000],
                                      existing_taxonomy=tax, model=classify_model)
        dom = cls.get("primary_domain") or old_dom
        if dom not in tax:
            tax.append(dom)
    pr_links = ((session.get("rollup") or {}).get("outputs") or {}).get("pr_links") or []
    units = resolve_work_units(agents, session, records)
    try:
        upsert_domain(conn, dom)
        if dom != old_dom:
            conn.execute(
                "UPDATE document_domains SET domain_path=? WHERE domain_path=? AND document_id IN "
                "(SELECT id FROM documents WHERE source_path=?)", (dom, old_dom, source_path))
        subs, spawned = _subagents(agents, records, segments)
        _set_doc_content(conn, group_id, session_rollup, _session_meta(session_key, session, pr_links, sess_hash,
                                                                  units.get("__session__"), subs))
        for aid in sorted(agent_content, key=_depth):
            a = agent_by_id[aid]
            parent_id = parents.get(aid)
            meta = _agent_meta(a, aid, parent_id, _depth(aid), units.get(aid))
            meta["children_hash"] = agent_content[aid][1]
            c, _, ex = agent_content[aid]
            if ex:
                _set_doc_content(conn, ex[0], c, meta)
            else:
                parent_title = title if parent_id is None else titles[parent_id]
                write_doc(conn, collection_id, c, SESSION_CONTENT_TYPE, "group", parent_title,
                          "classified", titles[aid], dom, metadata=meta, source_path=source_path)
        current = set()
        ppt = _phases_per_task(segments)
        for seg, summ, action in plan:
            aid, seq = seg["agent_id"], seg["seq"]
            current.add((aid, seq))
            if action == "reuse":
                # Same text, same summary; but a sub-agent it spawned may have been linked since.
                lm = _leaf_meta(seg, spawned)
                if lm is not None and stored[(aid, seq)]["leaf"]:
                    conn.execute("UPDATE documents SET metadata=? WHERE id=? AND metadata IS NOT ?",
                                 (json.dumps(lm), stored[(aid, seq)]["leaf"], json.dumps(lm)))
                continue
            if action == "replace":
                _invalidate_doc(conn, stored[(aid, seq)]["leaf"])
            leaf_id = write_doc(conn, collection_id, summ, SESSION_CONTENT_TYPE, "leaf", titles[aid],
                                "classified", _leaf_title(titles[aid], seg, ppt), dom,
                                metadata=_leaf_meta(seg, spawned), source_path=source_path)
            conn.execute(
                "INSERT INTO meridian_segments (session_key, segment_hash, agent_id, seq, summary, leaf_doc_id) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(session_key, agent_id, seq) DO UPDATE SET "
                "segment_hash=excluded.segment_hash, summary=excluded.summary, leaf_doc_id=excluded.leaf_doc_id",
                (session_key, seg["content_hash"], aid, seq, summ, leaf_id))
        for key, v in stored.items():
            if key not in current:
                _invalidate_doc(conn, v["leaf"])
                conn.execute("DELETE FROM meridian_segments WHERE session_key=? AND agent_id=? AND seq=?",
                             (session_key, key[0], key[1]))
        conn.execute("UPDATE meridian_sessions SET last_revision=?, lifecycle=?, updated_at=CURRENT_TIMESTAMP "
                     "WHERE session_key=?", (revision, session.get("lifecycle"), session_key))
        # invalidations never decrement; recount from active (invalid_at IS NULL) docs
        _recount_collection(conn, collection_id)
        for dp in {dom, old_dom}:
            conn.execute(
                "UPDATE domains SET document_count = (SELECT COUNT(*) FROM document_domains dd "
                "JOIN documents d ON d.id = dd.document_id WHERE dd.domain_path = ? AND d.invalid_at IS NULL) "
                "WHERE path = ?", (dp, dp))
        if reclassified:
            conn.execute("UPDATE meridian_sessions SET classified_final=1 WHERE session_key=?", (session_key,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    print(f"[ingest_meridian] session {session_key} re-derived at rev {revision}: "
          f"{sum(1 for p in plan if p[2] != 'reuse')} segments changed", flush=True)
    return "updated"


async def _process_session(conn, relay, sum_model, classify_model, taxonomy, fetch,
                           collection_id, item, sum_relay=None, segmentation: str = "segment",
                           *, classify_relay) -> str:
    """Returns 'ingested' | 'updated' | 'skipped' | 'retry' (empty model output)."""
    session_key = item.get("session_key")
    if not session_key:
        return "skipped"
    session = get_session(fetch, session_key)
    revision = session.get("revision", item.get("revision"))
    known = conn.execute("SELECT last_revision, group_doc_id FROM meridian_sessions WHERE session_key=?",
                         (session_key,)).fetchone()
    if known is not None:
        if revision is None or known[0] is None or revision <= known[0]:
            return "skipped"  # nothing new: no LLM calls, no writes
        return await _rederive_session(conn, relay, sum_model, fetch, collection_id, session_key,
                                       session, revision, known, classify_model, taxonomy,
                                       sum_relay=sum_relay, segmentation=segmentation,
                                       classify_relay=classify_relay)

    agents = get_agents(fetch, session_key)
    records = get_records(fetch, session_key)
    segments = _units(agents, records, segmentation)
    if not segments:
        return "skipped"

    title = _session_title(session_key, session)
    ctx = f"Session project: {session.get('cwd') or '(unknown)'}"

    # Units are independent: summarized up to the target's concurrency at once (results stay
    # in segment order); at the default of 1 this is the old one-by-one loop.
    srelay = sum_relay or relay
    limit = llm_concurrency(srelay)
    outs = await bounded_gather([lambda seg=seg: _summarize_unit(srelay, sum_model, ctx, seg)
                                 for seg in segments], limit)
    summaries = []  # (segment, summary)
    for seg, s in zip(segments, outs):
        if not s:
            print(f"[ingest_meridian] session {session_key}: empty segment summary, will retry", flush=True)
            return "retry"
        summaries.append((seg, s))

    by_agent: dict[str, list] = {}
    for seg, s in summaries:
        by_agent.setdefault(seg["agent_id"], []).append((seg, s))
    rollup_ctx = f"{ctx}\nStarted: {session.get('started_at')}"
    rcache: dict = {}
    session_rollup = await _rollup(sum_relay or relay, sum_model, rollup_ctx, [s for _, s in summaries], rcache)
    aids = list(by_agent)
    rolled = await bounded_gather([lambda aid=aid: _rollup(srelay, sum_model, rollup_ctx,
                                                          [s for _, s in by_agent[aid]], rcache)
                                   for aid in aids], limit)
    agent_rollups = {}
    for aid, r in zip(aids, rolled):
        if not r:
            return "retry"
        agent_rollups[aid] = r
    if not session_rollup:
        print(f"[ingest_meridian] session {session_key}: empty rollup, will retry", flush=True)
        return "retry"

    cls = await classify_document(relay=classify_relay, title=title, excerpt=session_rollup[:4000],
                                  existing_taxonomy=taxonomy, model=classify_model)
    dom = cls.get("primary_domain") or _UNCLASSIFIED_DOMAIN
    if dom not in taxonomy:
        taxonomy.append(dom)

    source_path = f"meridian:{session_key}"
    pr_links = ((session.get("rollup") or {}).get("outputs") or {}).get("pr_links") or []
    units = resolve_work_units(agents, session, records)
    subs, spawned = _subagents(agents, records, segments)
    parents = _resolve_parents(agents, records)
    # agents with segments, plus any agent on the path to the root of one (so parents exist)
    agent_by_id = {a["agent_id"]: a for a in agents}
    for seg in segments:
        agent_by_id.setdefault(seg["agent_id"], {"agent_id": seg["agent_id"], "agent_type": seg["agent_type"],
                                                 "parent_tool_use_id": seg["parent_tool_use_id"]})
        parents.setdefault(seg["agent_id"], None)
    depth = {s["agent_id"]: s["spawn_depth"] for s in segments}
    titles = {aid: _agent_title(title, a) for aid, a in agent_by_id.items()}

    def _depth(aid):
        d, cur, seen = 0, parents.get(aid), {aid}
        while cur and cur not in seen:
            seen.add(cur)
            d += 1
            cur = parents.get(cur)
        return depth.get(aid, d)

    try:
        upsert_domain(conn, dom)
        group_id = write_doc(
            conn, collection_id, session_rollup, SESSION_CONTENT_TYPE, "group", None, "classified",
            title, dom, source_path=source_path,
            metadata=_session_meta(session_key, session, pr_links,
                                   _children_hash([s for _, s in summaries]),
                                   units.get("__session__"), subs))
        for aid in sorted(by_agent_or_ancestors(by_agent, parents), key=_depth):
            a = agent_by_id[aid]
            parent_id = parents.get(aid)
            unresolved = aid != "main" and parent_id is None
            meta = {"agent_id": aid, "agent_type": a.get("agent_type"), "description": a.get("description"),
                    "parent_tool_use_id": a.get("parent_tool_use_id"), "spawn_depth": _depth(aid),
                    "workflow_id": a.get("workflow_id"), "relation": a.get("relation"),
                    "rollup": a.get("rollup"), "work_unit": units.get(aid),
                    "children_hash": _children_hash([s for _, s in by_agent.get(aid, [])])}
            if unresolved:
                meta["parent_unresolved"] = True
            parent_title = title if parent_id is None else titles[parent_id]
            content = agent_rollups.get(aid) or a.get("description") or "(no recorded activity)"
            write_doc(conn, collection_id, content, SESSION_CONTENT_TYPE, "group", parent_title,
                      "classified", titles[aid], dom, metadata=meta, source_path=source_path)
        ppt = _phases_per_task(segments)
        for aid, items in by_agent.items():
            for seg, s in items:
                leaf_id = write_doc(conn, collection_id, s, SESSION_CONTENT_TYPE, "leaf", titles[aid],
                                    "classified", _leaf_title(titles[aid], seg, ppt), dom,
                                    metadata=_leaf_meta(seg, spawned), source_path=source_path)
                conn.execute(
                    "INSERT INTO meridian_segments (session_key, segment_hash, agent_id, seq, "
                    "summary, leaf_doc_id) VALUES (?, ?, ?, ?, ?, ?)",
                    (session_key, seg["content_hash"], aid, seg["seq"], s, leaf_id))
        conn.execute(
            "INSERT INTO meridian_sessions (session_key, collection_id, last_revision, group_doc_id, "
            "lifecycle) VALUES (?, ?, ?, ?, ?)",
            (session_key, collection_id, revision, group_id, session.get("lifecycle")))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    print(f"[ingest_meridian] session {session_key} -> {dom}: {len(segments)} segment leaves", flush=True)
    return "ingested"


def by_agent_or_ancestors(by_agent: dict, parents: dict) -> set:
    out = set()
    for aid in by_agent:
        cur = aid
        while cur and cur not in out:
            out.add(cur)
            cur = parents.get(cur)
    return out


async def run_ingest_meridian(job: dict, db_path: str) -> None:
    """Pull changed sessions from meridian and write each as an agent_report tree. The poll
    cursor is whole-drain, process-all, commit-once: `list_changed_sessions` drains ALL pages
    into memory first, every changed session is then processed, and `meridian_cursor.updated_after`
    is advanced ONCE at the end. If any session returned "retry" (transient empty model output)
    the cursor is held, so the whole set is re-pulled and retried on the next pass (already-done
    sessions are cheap no-ops via the revision watermark)."""
    settings = get_settings()
    relay = Relay.from_settings(settings)
    config = json.loads(job["config"]) if job["config"] else {}
    collection_id = config["collection_id"]
    spec_id = config.get("spec_id")
    fetch = make_fetch(config["server_url"])
    segmentation = config.get("segmentation") or "segment"
    summ_relay = build_summarization_relay(settings)
    sum_relay, sum_model = resolve_summarization(
        settings, db_path, local_relay=relay, summ_relay=summ_relay)
    classify_relay, classify_model = resolve_model(
        "classification", settings, db_path, local_relay=relay, summ_relay=summ_relay)

    conn = get_connection(db_path)
    counts = {"ingested": 0, "updated": 0, "skipped": 0, "retry": 0}
    try:
        row = conn.execute("SELECT updated_after FROM meridian_cursor WHERE collection_id=?",
                           (collection_id,)).fetchone()
        cursor = row[0] if row else None
        taxonomy = [r[0] for r in conn.execute("SELECT path FROM domains")]

        items, next_cursor, _ = list_changed_sessions(fetch, cursor)
        for item in items:
            try:
                outcome = await _process_session(conn, relay, sum_model, classify_model, taxonomy,
                                                 fetch, collection_id, item, sum_relay=sum_relay,
                                                 segmentation=segmentation, classify_relay=classify_relay)
            except Exception as e:  # one bad session must not block the cursor for all the rest
                print(f"[ingest_meridian] session {item.get('session_key')}: {type(e).__name__}: {e}, "
                      "will retry", flush=True)
                outcome = "retry"
            counts[outcome] += 1

        if counts["retry"] == 0 and next_cursor and next_cursor != cursor:
            conn.execute("INSERT INTO meridian_cursor (collection_id, updated_after) VALUES (?, ?) "
                         "ON CONFLICT(collection_id) DO UPDATE SET updated_after=excluded.updated_after",
                         (collection_id, next_cursor))

        stranded = conn.execute("SELECT 1 FROM documents WHERE content_type = ? AND status = 'classified' "
                                "AND silo_id = ? LIMIT 1", (SESSION_CONTENT_TYPE, collection_id)).fetchone()
        pending = conn.execute("SELECT 1 FROM jobs WHERE type = 'extract_batch' AND status IN "
                               "('queued','running') LIMIT 1").fetchone()
        if stranded and not pending and spec_id:
            conn.execute("INSERT INTO jobs (id, type, target, status, config) VALUES (?, 'extract_batch', ?, "
                         "'queued', ?)", (str(uuid.uuid4()), collection_id,
                                          json.dumps({"spec_id": spec_id, "scope": SESSION_CONTENT_TYPE})))
        if counts["ingested"] or counts["updated"]:
            mark_graph_dirty(conn)
        conn.execute("UPDATE jobs SET result = ? WHERE id = ?", (json.dumps(counts), job["id"]))
        conn.commit()
        print(f"[ingest_meridian] done: {counts}", flush=True)
    finally:
        conn.close()
