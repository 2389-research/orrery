# ABOUTME: Agent-tubes lake -> code-session collection, on a schedule. Keeps only an index of
# ABOUTME: which lake bundles hold each session; rebuilds changed sessions and reuses ingest_meridian.
"""One pass:

1. List the lake's bundles in the window (max(floor, now - lateness)) and take the unseen ones.
2. For each, fetch it, split it into streams, map each stream to its session (the mapping is
   decided once and kept: the header that names a Codex/pi session is only in one bundle), and
   record (session, bundle digest). The session is marked dirty. No line content is stored.
   Each bundle is its own short transaction; nothing is held open across a download.
3. Sessions that have gone quiet are marked dirty once more, so they reach lifecycle "ended"
   (which triggers the ingest's one final reclassification).
4. For each dirty session, re-fetch its bundles, assemble its records in memory, and hand them
   to ingest_meridian's per-session code through a fetch shim. That code is incremental: a task
   chunk whose text hash is unchanged keeps its summary, and rollups re-run only when a child
   changed. So new lines cost the boundary chunk, the new chunks and the rollups above them.

The lake is the only copy of the raw lines. Orrery keeps summaries plus this index.
"""

from __future__ import annotations

import json
import time
import uuid
from collections import OrderedDict, defaultdict

from orrery_relay import Relay

from ..config import get_settings
from ..db import get_connection, mark_graph_dirty
from ..summarization_relay import build_summarization_relay
from ..summarization_route import resolve_summarization
from ..model_route import resolve_model
from .ingest_meridian import SESSION_CONTENT_TYPE, _process_session
from .tubes_lake import (Frame, LakeAuthError, LakeClient, LakePermanentError, LakeTransientError, Receipt,
                         parse_bundle)
from .tubes_translate import StreamInfo, identify, missing_header, translate

SUPPORTED_AGENTS = {"claude", "codex", "pi"}
MAX_ATTEMPTS = 10                  # per bundle, before it is dead
MAX_CONSECUTIVE_LAKE_FAILURES = 5  # then stop the pass: the lake is down, not the bundles
BUILD_WITHOUT_MISSING_AFTER = 3    # failed rebuilds before a session is built without a bundle
ENDED_AFTER_MS = 2 * 3600 * 1000   # no new lines for 2h: lifecycle "ended" (one final reclassify)
CACHE_BYTES = 256 << 20            # downloaded bundles kept per pass (LRU)


class LakeDown(RuntimeError):
    """Too many consecutive transient lake failures: stop the pass, charge no bundle for it."""


class MissingBundles(RuntimeError):
    """A session's bundle couldn't be fetched this pass; don't build it partially (yet)."""


def contributor_of(r: Receipt, aliases: dict) -> str:
    return aliases.get(r.uploader, r.uploader)


def session_key_for(uploader: str, host: str, session_id: str) -> str:
    # The uploader as the lake knows it, never the alias: renaming someone must not split
    # their sessions. The alias is display metadata (contributor).
    return f"tubes:{uploader}@{host}/{session_id}"


class FrameCache:
    """Bundle frames grouped by stream, fetched on demand and kept in a bounded LRU, so a big
    first run doesn't hold every bundle of the pass in memory."""

    def __init__(self, client: LakeClient, max_bytes: int = CACHE_BYTES):
        self.client = client
        self.max_bytes = max_bytes
        self._lru: OrderedDict[str, tuple[int, dict[str, list[Frame]]]] = OrderedDict()
        self._bytes = 0
        self.fetched = 0

    def streams(self, digest: str) -> dict[str, list[Frame]]:
        if digest in self._lru:
            self._lru.move_to_end(digest)
            return self._lru[digest][1]
        data = self.client.raw(digest)
        frames, _ = parse_bundle(data)
        by: dict[str, list[Frame]] = defaultdict(list)
        for f in frames:
            by[f.s].append(f)
        for fs in by.values():
            fs.sort(key=lambda f: (f.g, f.o))
        self.fetched += 1
        self._lru[digest] = (len(data), dict(by))
        self._bytes += len(data)
        while self._bytes > self.max_bytes and len(self._lru) > 1:
            _, (n, _) = self._lru.popitem(last=False)
            self._bytes -= n
        return self._lru[digest][1]


# ── step 2: index new bundles ────────────────────────────────────────────────────────────

def _index_bundle(conn, collection_id: str, r: Receipt, cache: FrameCache, aliases: dict,
                  allow_defer: bool) -> bool:
    """Map the bundle's streams to sessions and record (session, digest). Returns False if the
    bundle continues a stream whose header we haven't seen yet (defer it within the pass).
    The download happens before any write, so no transaction is open across it."""
    streams = cache.streams(r.digest)
    contributor = contributor_of(r, aliases)
    plans = []
    for sid, frames in streams.items():
        row = conn.execute("SELECT info, session_key FROM tubes_streams WHERE collection_id=? AND stream_id=?",
                           (collection_id, sid)).fetchone()
        if row is None:
            if allow_defer and missing_header(r.agent, frames):
                return False
            info = identify(r.agent, frames)
            plans.append((sid, info, session_key_for(r.uploader, r.host, info.session_id), True, frames))
        else:
            plans.append((sid, StreamInfo.from_json(row[0]), row[1], False, frames))
    for sid, info, skey, new, frames in plans:
        if new:
            conn.execute(
                "INSERT INTO tubes_streams (collection_id, stream_id, agent, info, session_key, contributor, host) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (collection_id, sid, r.agent, info.to_json(), skey, contributor, r.host))
        elif info.provisional and not info.cwd:
            found = identify(r.agent, frames)
            if not found.provisional and found.cwd:
                info.cwd = found.cwd   # keep the stand-in id (lines are already filed under it)
                conn.execute("UPDATE tubes_streams SET info=? WHERE collection_id=? AND stream_id=?",
                             (info.to_json(), collection_id, sid))
        added = conn.execute("INSERT OR IGNORE INTO tubes_session_bundles (collection_id, session_key, digest) "
                             "VALUES (?, ?, ?)", (collection_id, skey, r.digest)).rowcount
        last = max((f.t for f in frames), default=r.last_ts) or r.last_ts
        conn.execute(
            "INSERT INTO tubes_sessions (collection_id, session_key, contributor, host, dirty, revision, last_ts) "
            "VALUES (?, ?, ?, ?, 1, 1, ?) ON CONFLICT(collection_id, session_key) DO UPDATE SET "
            "dirty=1, revision=revision+?, last_ts=max(coalesce(last_ts, 0), excluded.last_ts), "
            "contributor=excluded.contributor, updated_at=CURRENT_TIMESTAMP",
            (collection_id, skey, contributor, r.host, last, 1 if added else 0))
    return True


def index_new_bundles(conn, client: LakeClient, collection_id: str, cache: FrameCache, *,
                      aliases: dict, since_ms: int, until_ms: int | None = None, log=print) -> dict:
    receipts = client.list_since(since_ms)
    if until_ms:  # backfill/prototype: pretend it's earlier than it is
        receipts = [r for r in receipts if r.first_ts <= until_ms]
    done = {d for (d,) in conn.execute(
        "SELECT digest FROM tubes_bundles WHERE collection_id=? AND status IN ('done','dead')", (collection_id,))}
    st = {"listed": len(receipts), "new": 0, "indexed": 0, "deferred": 0, "failed": 0, "dead": 0,
          "skipped": 0, "blocked": 0}
    todo = []
    for r in receipts:
        if r.digest in done:
            continue
        if r.quarantine or r.agent not in SUPPORTED_AGENTS:
            # Not marked: a released quarantine or newly supported agent is picked up later.
            st["skipped"] += 1
            continue
        todo.append(r)
    todo.sort(key=lambda r: (r.first_ts, r.digest))
    st["new"] = len(todo)
    blocked: set[tuple[str, str]] = set()   # (uploader, host) with a failed bundle this pass
    consecutive = 0
    for rnd in (0, 1):
        later = []
        for r in todo:
            key = (r.uploader, r.host)
            if key in blocked:
                # A failed bundle may hold a stream's header; indexing this person+machine's later
                # bundles now could file their streams under a stand-in session for good.
                st["blocked"] += 1
                continue
            try:
                ok = _index_bundle(conn, collection_id, r, cache, aliases, allow_defer=(rnd == 0))
            except LakeAuthError:
                conn.rollback()
                client.probe()   # raises if the token is really refused: stop the pass
                _fail(conn, collection_id, r, "refused by the lake (HTTP 401/403)", permanent=False)
                blocked.add(key)
                st["failed"] += 1
                continue
            except LakePermanentError as e:
                conn.rollback()
                _fail(conn, collection_id, r, str(e), permanent=True)
                st["dead"] += 1
                log(f"[sync_tubes] bundle {r.digest[:12]} is dead: {e}")
                continue
            except LakeTransientError as e:
                conn.rollback()
                consecutive += 1
                if consecutive >= MAX_CONSECUTIVE_LAKE_FAILURES:
                    raise LakeDown(f"{consecutive} lake failures in a row; last: {e}") from None
                dead = _fail(conn, collection_id, r, str(e), permanent=False)
                blocked.add(key)
                st["dead" if dead else "failed"] += 1
                continue
            except Exception as e:  # noqa: BLE001 - a bad bundle (our bug or its bytes) must not stop the pass
                conn.rollback()
                dead = _fail(conn, collection_id, r, f"{type(e).__name__}: {e}", permanent=False)
                blocked.add(key)
                st["dead" if dead else "failed"] += 1
                log(f"[sync_tubes] bundle {r.digest[:12]} failed: {type(e).__name__}: {e}")
                continue
            consecutive = 0
            if not ok:
                later.append(r)
                continue
            conn.execute("INSERT OR REPLACE INTO tubes_bundles (collection_id, digest, status, last_ts) "
                         "VALUES (?, ?, 'done', ?)", (collection_id, r.digest, r.last_ts))
            conn.commit()
            st["indexed"] += 1
        todo = later
        if not todo:
            break
    st["deferred"] = len(todo)
    return st


def _fail(conn, collection_id, r: Receipt, err: str, permanent: bool) -> bool:
    row = conn.execute("SELECT attempts FROM tubes_bundles WHERE collection_id=? AND digest=?",
                       (collection_id, r.digest)).fetchone()
    attempts = (row[0] if row else 0) + 1
    dead = permanent or attempts >= MAX_ATTEMPTS
    conn.execute("INSERT OR REPLACE INTO tubes_bundles (collection_id, digest, status, attempts, last_ts, error) "
                 "VALUES (?, ?, ?, ?, ?, ?)",
                 (collection_id, r.digest, "dead" if dead else "failed", attempts, r.last_ts, err[:500]))
    conn.commit()
    return dead


def mark_quiet_sessions(conn, collection_id: str, now_ms: int) -> int:
    """Re-dirty ingested sessions that went quiet but aren't recorded as ended yet, so their
    lifecycle flips (and the ingest's final reclassification runs) without needing new lines."""
    n = conn.execute(
        "UPDATE tubes_sessions SET dirty=1 WHERE collection_id=? AND dirty=0 AND last_ts IS NOT NULL "
        "AND last_ts < ? AND session_key IN (SELECT session_key FROM meridian_sessions "
        "WHERE coalesce(lifecycle, '') != 'ended')",
        (collection_id, now_ms - ENDED_AFTER_MS)).rowcount
    conn.commit()
    return n


# ── step 4: assemble a session from its bundles ──────────────────────────────────────────

def _link_subagents(agents: dict, records: list[dict]) -> None:
    """Claude subagent transcripts in the lake carry no meta.json, so find the spawn in the
    parent's records: the Task/Agent tool_result's `toolUseResult.agentId` names the subagent,
    and its tool_use id plus input give parent_tool_use_id, agent_type and description."""
    tool_inputs = {}
    for r in records:
        raw = r.get("raw") if isinstance(r.get("raw"), dict) else {}
        msg = raw.get("message") if isinstance(raw.get("message"), dict) else {}
        for b in msg.get("content") if isinstance(msg.get("content"), list) else []:
            if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("id"):
                tool_inputs[b["id"]] = b.get("input") if isinstance(b.get("input"), dict) else {}
    for r in records:
        raw = r.get("raw") if isinstance(r.get("raw"), dict) else {}
        tur = raw.get("toolUseResult")
        aid = tur.get("agentId") if isinstance(tur, dict) else None
        if not aid or aid not in agents or agents[aid].get("parent_tool_use_id"):
            continue
        msg = raw.get("message") if isinstance(raw.get("message"), dict) else {}
        for b in msg.get("content") if isinstance(msg.get("content"), list) else []:
            if isinstance(b, dict) and b.get("type") == "tool_result" and b.get("tool_use_id"):
                inp = tool_inputs.get(b["tool_use_id"], {})
                agents[aid].update({"parent_tool_use_id": b["tool_use_id"],
                                    "agent_type": inp.get("subagent_type") or agents[aid].get("agent_type"),
                                    "description": inp.get("description") or agents[aid].get("description")})
                break


def assemble_session(conn, collection_id: str, session_key: str, cache: FrameCache,
                     now_ms: int | None = None, allow_missing: bool = False,
                     log=print) -> tuple[dict, list[dict], list[dict]]:
    """(session, agents, records) in the shapes ingest_meridian's fetch helpers return.
    Raises MissingBundles if a bundle can't be fetched, unless allow_missing."""
    streams = {sid: (agent, StreamInfo.from_json(info), contributor) for sid, agent, info, contributor in conn.execute(
        "SELECT stream_id, agent, info, contributor FROM tubes_streams WHERE collection_id=? AND session_key=?",
        (collection_id, session_key))}
    digests = [d for (d,) in conn.execute(
        "SELECT digest FROM tubes_session_bundles WHERE collection_id=? AND session_key=?",
        (collection_id, session_key))]
    srow = conn.execute("SELECT revision, last_ts FROM tubes_sessions WHERE collection_id=? AND session_key=?",
                        (collection_id, session_key)).fetchone()
    frames: dict[str, dict[tuple, Frame]] = defaultdict(dict)
    missing = []
    for d in digests:
        try:
            by_stream = cache.streams(d)
        except LakeAuthError:
            cache.client.probe()   # a revoked token stops the pass; one refused bundle doesn't
            missing.append((d, "refused (401/403)"))
            continue
        except (LakePermanentError, LakeTransientError) as e:
            missing.append((d, str(e)))
            continue
        for sid in streams.keys() & by_stream.keys():
            for f in by_stream[sid]:
                frames[sid][(f.g, f.o)] = f
    if missing:
        if not allow_missing:
            raise MissingBundles(f"{len(missing)} bundle(s) unavailable, first: {missing[0][0][:12]} {missing[0][1]}")
        log(f"[sync_tubes] {session_key}: building without {len(missing)} unavailable bundle(s)")
    records: list[dict] = []
    for idx, (sid, (agent, info, _)) in enumerate(sorted(streams.items())):
        fs = sorted(frames.get(sid, {}).values(), key=lambda f: (f.g, f.o))
        if not fs:
            continue
        for rec in translate(agent, fs, StreamInfo(**vars(info))):
            rec["_order"] = (idx,) + rec["_order"]
            records.append(rec)
    # one record per uuid (duplicated log files, rewritten generations), then time order
    seen, uniq = set(), []
    for rec in sorted(records, key=lambda r: (r["sort_ts"] or "", r["_order"])):
        u = rec.get("uuid")
        if u and u in seen:
            continue
        if u:
            seen.add(u)
        uniq.append(rec)
    for i, rec in enumerate(uniq):
        rec.pop("_order", None)
        rec["seq"] = i

    ts = [r["sort_ts"] for r in uniq if r.get("sort_ts")]
    now_ms = now_ms or int(time.time() * 1000)
    last_ms = srow[1] if srow and srow[1] else (_iso_ms(ts[-1]) if ts else None)
    ended = bool(last_ms and now_ms - last_ms > ENDED_AFTER_MS)

    agents: dict[str, dict] = {"main": {"agent_id": "main", "agent_type": None, "parent_tool_use_id": None}}
    claude_subagents = set()
    for _, info, _ in streams.values():
        if info.agent_id and info.agent_id not in agents:
            # Codex/pi children name their parent session directly: hang them from main.
            parent = "main" if info.agent in ("codex", "pi") else None
            agents[info.agent_id] = {"agent_id": info.agent_id, "agent_type": None,
                                     "parent_tool_use_id": None, "parent_agent_id": parent}
            if info.agent == "claude":
                claude_subagents.add(info.agent_id)
    for rec in uniq:
        if rec["agent_id"] != "main" and rec["agent_id"] not in agents:
            agents[rec["agent_id"]] = {"agent_id": rec["agent_id"], "agent_type": None, "parent_tool_use_id": None}
    _link_subagents(agents, uniq)
    with_lines = {r["agent_id"] for r in uniq}
    for aid, a in agents.items():
        # The ingest folds a linked child into its parent's summaries. If the parent has no lines
        # here (its log predates the lake window, or never synced), folding would drop the child's
        # work entirely, so the child stands as a root instead.
        if a.get("parent_agent_id") and a["parent_agent_id"] not in with_lines:
            a["parent_agent_id"] = None
        # A Claude subagent still running has no Task result yet, so it can't be linked. While
        # the session is live, hold it under main (no summaries of its own) rather than
        # summarizing it as a root and throwing that away when the link arrives. If the session
        # ends without a link, it becomes a root then.
        if (aid in claude_subagents and not a.get("parent_tool_use_id") and not ended
                and "main" in with_lines):
            a["parent_agent_id"] = "main"
            a["link_pending"] = True

    cwds = [i.cwd for _, i, _ in streams.values() if i.cwd and not i.agent_id] or \
        [i.cwd for _, i, _ in streams.values() if i.cwd]
    branch = next((r["raw"].get("gitBranch") for r in reversed(uniq)
                   if isinstance(r.get("raw"), dict) and r["raw"].get("gitBranch")), None)
    rev = srow[0] if srow and srow[0] else len(uniq)
    session = {
        "session_key": session_key, "cwd": cwds[0] if cwds else None, "git_branch": branch,
        "started_at": ts[0] if ts else None, "last_activity_at": ts[-1] if ts else None,
        "contributor": next(iter(streams.values()))[2] if streams else None,
        # Monotonic: bumped when a bundle joins (never derived from a record count, which a
        # vanished bundle could shrink), with the lifecycle as the low bit so "ended" is a change.
        "revision": rev * 2 + (1 if ended else 0),
        "lifecycle": "ended" if ended else "active",
        "rollup": {}, "source": "agent-tubes",
    }
    return session, list(agents.values()), uniq


def _iso_ms(s: str) -> int | None:
    from datetime import datetime
    try:
        return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return None


def session_fetch(session: dict, agents: list[dict], records: list[dict]):
    """A stand-in for meridian_reader.make_fetch over one assembled session."""
    def fetch(path, params=None):
        if path.endswith("/agents"):
            return {"items": agents}
        if path.endswith("/records"):
            return {"items": records, "next_page_token": None}
        return session
    return fetch


# ── the job ──────────────────────────────────────────────────────────────────────────────

async def run_sync_tubes(job: dict, db_path: str) -> None:
    """Worker job. config: collection_id, spec_id, server, token_file, aliases {uploader: name},
    floor_hours (first-run reach-back, default 48), lateness_hours (default 336),
    segmentation (default "task"), session_limit (optional cap per pass), index_only and
    session_keys (dry runs / targeted runs), until_ms (testing: ignore bundles listed after it)."""
    config = json.loads(job["config"]) if job.get("config") else {}
    collection_id = config["collection_id"]
    with open(config["token_file"]) as fh:
        token = fh.read().strip()
    client = LakeClient(config["server"], token)
    aliases = config.get("aliases") or {}
    now_ms = int(time.time() * 1000)
    as_of = config.get("until_ms") or now_ms

    settings = get_settings()
    relay = Relay.from_settings(settings)
    sum_relay, sum_model = resolve_summarization(settings, db_path, local_relay=relay,
                                                 summ_relay=build_summarization_relay(settings))
    conn = get_connection(db_path)
    try:
        # The per-session ledger the ingest reuses (meridian_sessions/segments) is keyed by
        # session_key alone, so two tubes collections in one workspace would see each other's
        # sessions as already ingested and skip them. One lake collection per workspace.
        other = conn.execute("SELECT id FROM collections WHERE kind='tubes' AND id != ? LIMIT 1",
                             (collection_id,)).fetchone()
        if other:
            raise RuntimeError(f"workspace already has agent-tubes collection {other[0]}; one per workspace")
        row = conn.execute("SELECT floor_ms FROM tubes_cursor WHERE collection_id=?", (collection_id,)).fetchone()
        floor_ms = row[0] if row and row[0] else now_ms - int(float(config.get("floor_hours", 48)) * 3600 * 1000)
        if not row:
            conn.execute("INSERT INTO tubes_cursor (collection_id, floor_ms) VALUES (?, ?)", (collection_id, floor_ms))
            conn.commit()
        since_ms = max(floor_ms, now_ms - int(float(config.get("lateness_hours", 336)) * 3600 * 1000))

        cache = FrameCache(client)
        st = index_new_bundles(conn, client, collection_id, cache, aliases=aliases, since_ms=since_ms,
                               until_ms=config.get("until_ms"))
        st["quiet"] = mark_quiet_sessions(conn, collection_id, as_of)
        print(f"[sync_tubes] index: {st}", flush=True)

        # Sessions that keep failing go to the back, so they can't starve the rest under a limit.
        dirty = [k for (k,) in conn.execute(
            "SELECT session_key FROM tubes_sessions WHERE collection_id=? AND dirty=1 "
            "ORDER BY attempts, coalesce(last_attempt_at, ''), updated_at", (collection_id,))]
        if config.get("index_only"):     # map the lake, summarize nothing (dry runs, big backfills)
            dirty = []
        if config.get("session_keys"):   # targeted runs: only these sessions this pass
            wanted = set(config["session_keys"])
            dirty = [k for k in dirty if k in wanted]
        if config.get("session_limit"):
            dirty = dirty[:int(config["session_limit"])]
        # Where this noosphere classifies (per-noosphere model targets; e.g. aibox2).
        classify_relay, classify_model = resolve_model("classification", settings, db_path, local_relay=relay)
        taxonomy = [r[0] for r in conn.execute("SELECT path FROM domains")]
        counts = {"ingested": 0, "updated": 0, "skipped": 0, "retry": 0}
        for skey in dirty:
            attempts = conn.execute("SELECT attempts FROM tubes_sessions WHERE collection_id=? AND session_key=?",
                                    (collection_id, skey)).fetchone()[0] or 0
            try:
                session, agents, records = assemble_session(
                    conn, collection_id, skey, cache, now_ms=as_of,
                    allow_missing=attempts >= BUILD_WITHOUT_MISSING_AFTER)
                outcome = await _process_session(
                    conn, relay, sum_model, classify_model, taxonomy,
                    session_fetch(session, agents, records), collection_id,
                    {"session_key": skey, "revision": session["revision"]},
                    sum_relay=sum_relay, segmentation=config.get("segmentation") or "task",
                    classify_relay=classify_relay)
            except LakeAuthError:
                raise
            except Exception as e:  # noqa: BLE001 - one bad session must not block the rest
                conn.rollback()
                print(f"[sync_tubes] session {skey}: {type(e).__name__}: {e}, will retry", flush=True)
                outcome = "retry"
            counts[outcome] += 1
            if outcome == "retry":
                conn.execute("UPDATE tubes_sessions SET attempts=attempts+1, last_attempt_at=CURRENT_TIMESTAMP "
                             "WHERE collection_id=? AND session_key=?", (collection_id, skey))
            else:
                conn.execute("UPDATE tubes_sessions SET dirty=0, attempts=0, last_attempt_at=CURRENT_TIMESTAMP "
                             "WHERE collection_id=? AND session_key=?", (collection_id, skey))
            conn.commit()

        spec_id = config.get("spec_id")
        stranded = conn.execute("SELECT 1 FROM documents WHERE content_type=? AND status='classified' "
                                "AND silo_id=? LIMIT 1", (SESSION_CONTENT_TYPE, collection_id)).fetchone()
        pending = conn.execute("SELECT 1 FROM jobs WHERE type='extract_batch' AND status IN "
                               "('queued','running') LIMIT 1").fetchone()
        if stranded and not pending and spec_id:
            conn.execute("INSERT INTO jobs (id, type, target, status, config) VALUES (?, 'extract_batch', ?, "
                         "'queued', ?)", (str(uuid.uuid4()), collection_id,
                                          json.dumps({"spec_id": spec_id, "scope": SESSION_CONTENT_TYPE})))
        if counts["ingested"] or counts["updated"]:
            mark_graph_dirty(conn)
        result = {"index": st, "sessions": counts, "bundles_fetched": cache.fetched,
                  "dirty_remaining": conn.execute("SELECT COUNT(*) FROM tubes_sessions WHERE collection_id=? "
                                                  "AND dirty=1", (collection_id,)).fetchone()[0]}
        conn.execute("UPDATE jobs SET result=? WHERE id=?", (json.dumps(result), job["id"]))
        conn.commit()
        print(f"[sync_tubes] done: {result}", flush=True)
    finally:
        conn.close()
