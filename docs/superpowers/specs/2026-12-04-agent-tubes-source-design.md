# Agent-tubes source: lake → code-session collection, without meridian

## Why

We read the agent-tubes lake (opt-in Claude Code, Codex and pi logs from people in the org)
through meridian, a separate service that assembled raw lines into sessions and stored a full
copy of them. Running another service, plus a second copy of the lake, is a dependency we
don't want (Harper's point). Orrery already has a tested code-session ingest. It only needs the
lake's lines assembled into sessions, which is mostly a JSON-to-JSON transformation plus some
bookkeeping.

The goal is unchanged: a live view of what agents across the org are doing. Sessions are
ingested while they're still running, not after they end.

## Decisions

- **The lake is the only copy of the raw lines.** Orrery stores task summaries and rollups (as
  today), plus an index of which lake bundles hold each session. It never stores line content.
- **Poll on a schedule (hourly).** Each pass:
  1. List the lake's bundles in the window and take the unseen ones.
  2. Fetch each, split it into streams, map each stream to its session (decided once and kept:
     a Codex/pi session header sits in only one bundle), and record (session, bundle digest).
     The session is marked dirty.
  3. For each dirty session, re-fetch its bundles, assemble its records in memory, and hand
     them to `ingest_meridian`'s per-session code.
- **Reuse the code-session ingest unchanged.** It reads sessions through a `fetch` callable.
  `sync_tubes` passes a stand-in over the assembled session, so task units, summaries,
  rollups, `occurred_at`, classification and the collection layout all come from the existing,
  tested code.
- **Incremental like the repo collection.** Chunks are cut from the start of each task in
  order, and each chunk's summary is keyed by a hash of its text. When lines are appended, the
  finished chunks are reused. Only the boundary chunk, the new chunks, and the rollups above
  them call the model. This is the same shape as the repo flow: changed file, then module
  and repo rollups.
- **Late lines just come in later.** A bundle that reaches the lake late adds its digest to the
  session's list, and the session updates on the next pass.
- **Translation is meridian's.** `tubes_translate.py` is a port of meridian's reviewed
  `internal/tubes/translate.go`:
  - Claude lines pass through.
  - Codex and pi lines are rewritten into the Claude transcript shape.
  - Every record keeps a `_tubes` {agent, s, g, o} pointer to its original lake line.
  - Bundle parsing (split-line rejoin, hash check) is from `frames.go`.
- **Subagents.** Claude subagent logs in the lake have no `meta.json`. The spawn is found in
  the parent's records instead: the Task tool result's `toolUseResult.agentId` gives
  parent_tool_use_id, agent_type and description. Codex/pi child sessions name their parent
  directly. A child whose parent has no lines in the window stands as a root, because folding
  it into an empty parent would drop its work.

## Bookkeeping tables

| Table | Holds |
|---|---|
| `tubes_cursor` | the first-run floor per collection |
| `tubes_bundles` | digests processed (done / failed with attempts / dead / skipped) |
| `tubes_streams` | stream → session mapping (+ agent, contributor, host) |
| `tubes_session_bundles` | session → bundle digests (the index used to rebuild) |
| `tubes_sessions` | per session: contributor, host, dirty flag |

Per-session summary memoization reuses `meridian_sessions` and `meridian_segments`. They're
keyed by `session_key` alone, so a workspace has at most one tubes collection (the job refuses a
second). Session keys use the lake uploader name, not the alias, so renaming someone doesn't
split their sessions.

## Failure handling (from review)

- Each bundle is indexed in its own short transaction, after its download. Nothing is held
  open across the network.
- Downloads are kept in a bounded cache (256 MB per pass).
- A 401/403 on one bundle probes the token. Only a refused listing stops the pass; otherwise
  that bundle counts a failed attempt.
- A failed bundle blocks its uploader+host for the rest of the pass, as meridian did. It may
  hold a stream's header.
- Five transient lake failures in a row stop the pass without charging bundles.
- Quarantined and unsupported-agent bundles are skipped without being marked, so they're read
  if released or supported later.
- A session isn't built with a missing bundle until it has failed three rebuilds.
- Sessions that keep failing go to the back of the queue.
- The session revision only goes up: it's bumped when a bundle joins the session, and its low
  bit is the lifecycle. Each pass re-dirties sessions that went quiet, so they reach "ended"
  (the one final reclassification) without new lines.
- A Claude subagent still running (no Task result yet) is held under main while the session is
  live, rather than summarized as a root and discarded when the link arrives.

## Left to the builder / later

- Wiring as a watched source type (`tubes`) on the worker sweep, plus a route to create it.
  The prototype runs the job directly.
- Pruning the index for sessions idle longer than the lake's lateness window.
- A short-lived bundle cache if re-downloads grow. At a week of the whole org (about 10,000
  bundles) they're fine.
- Retiring meridian on the Spark once this is running there.
