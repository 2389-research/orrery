# Querying the agent tubes sessions noosphere

For anyone building on Orrery's view of the office's agent work (Claude Code, Codex, pi sessions),
for example an Ikebana-style showcase. Checked against the Spark on 2026-12-07 (orrery main `2b69b86`).

## Where it is

| | |
|---|---|
| API | `http://spark-1dcc:8100` (tailnet) or `http://192.168.23.172:8100` (office LAN). Same API behind the web UI's `/api` on `:3100`. No auth. |
| Noosphere | **agent tubes sessions**, id `6c6c2fae`. Send the header `X-Workspace-Id: 6c6c2fae` on every call. |
| Collection | `73a46e6e-d77e-42a6-a162-f58bdf6e08c2` ("Agent sessions", kind `tubes`, provenance `agent_report`). |
| Freshness | Updated every 15 min from the agent-tubes lake, plus entity extraction after each pass. Typical lag: 15–20 min. |
| Coverage | From 2026-12-05 ~05:00 UTC onward (48 h backfill, then continuous). |
| Viewer | `http://192.168.23.172:3100/n/6c6c2fae/orrery` |

## The data model: three levels per session

Every session becomes a small tree. All three levels are documents with `content_type =
"session_intent"`, and all share the session's `source_path` (`meridian:tubes:<uploader>@<host>/<session-uuid>`).

| Level | Title pattern | What `content` is | Use it for |
|---|---|---|---|
| **Session** (root group) | `Session 01a25145 — hadaashboard` | A neutral multi-paragraph summary of the whole session: goal, approach, outcome. Rewritten in place as the session grows. | **The main unit for a showcase.** |
| **Agent** (group under the session) | `Session e786cff3 — artifact-host · main` (or `· <subagent>`) | A summary of one agent's part: the main agent, or a sub-agent it spawned. | How the work was done: fan-out, sub-agents. |
| **Task** (leaf) | `Session 9f45d8b4 — Noospheric-Orrery · main · task 46` | One task: a user prompt and what the agent did. See the privacy note. | Precise timing and what happened in a time window. |

> **Privacy: read before using task leaves.** Leaves with `metadata.unit = "extractive"` hold the
> user's prompt and the agent's reply nearly verbatim (`Asked: … / Agent: …`). Treat leaf **text** as
> private: use leaves for *timing and grouping*, and take everything you display from the session
> and agent summaries, which are neutral rewrites.

### Metadata (only via `GET /documents/{id}?include=metadata`)

The list endpoints don't return metadata; fetch it per document.

**Session level**

```json
{
  "session_key": "tubes:harper@disaster/01a25145-…",
  "contributor": "harper",              // uploader, after aliases (michaelsugimura → sugi)
  "cwd": "/Users/harper/Public/src/2389/hadaashboard",
  "git_branch": null,
  "lifecycle": "active",                // active | inactive | ended
  "started_at": "2026-12-07T16:11:51.859000Z",
  "last_activity_at": "2026-12-07T16:30:06.429000Z",
  "occurred_at": "2026-12-07 16:11:51", // = start; this is what time slicing uses
  "pr_links": [],                       // PR URLs seen in the session
  "subagent_count": 2,                  // sub-agents spawned in the session (any agent type)
  "subagents": [                        // first 200, by start time
    {"agent_id": "a55b14fa28db152c8", "agent_type": "general-purpose",
     "description": "Spec review: slice 5d data and stores", "parent_agent_id": "main",
     "spawn_depth": 1, "task": 0, "started_at": "2026-12-05 13:58:06", "ended_at": "2026-12-05 14:00:07"}
  ],
  "work_unit": {"key": "github.com/2389-research/orrery", "keys": [...],
                "units": [{"key": "...", "source": "git_remote", "repo_remote": "github.com/2389-research/orrery",
                           "repo_name": "orrery", "repo_root": "...", "git_branch": "main", "pr_links": [], ...}]}
}
```

`work_unit` is how a session maps to a **repo or project**. `work_unit.key` is the stable project
key: the git remote when there is one (`source: "git_remote"`, e.g. `github.com/2389-research/orrery`),
otherwise the folder name (`source: "folder"`, e.g. `hadaashboard`). `units[].repo_name` and
`repo_remote` name the repo.

**Agent level:** `agent_id` (`main` or a sub-agent id), `agent_type`, `description` (the task the
parent gave a sub-agent), `spawn_depth`, `parent_tool_use_id`, `work_unit`. **No `occurred_at`.**

**Task leaf:** `agent_id`, `task` (number), `phase`, `prompt` (truncated, private), `occurred_at`,
`ended_at`, `unit` (`extractive` for verbatim tasks), and `subagents` (ids of the sub-agents this
task spawned, or null).

**Sub-agents** (orrery#149 and later): `agent_type` and `description` come from Claude Code's Task
call (Explore, general-purpose, code reviewers…); pi and Codex report neither. `task` is the
parent's task that spawned it (by the spawn call, else by time). `parent_agent_id: null` means the
parent couldn't be resolved. Counting sub-agents active in a window: those whose
`started_at`–`ended_at` overlaps it (end = last recorded line). Clint's `pirun-*` worker, scout and
reviewer runs appear as separate sessions, not as sub-agents.

Every document also has `domains` (taxonomy paths such as `software/dev-process/code-review`) in
list responses, and `entities` (extracted concepts, tools, repos, people) from `GET /documents/{id}`.

## Slicing by time

`GET /documents`, `GET /search` and `GET /entities` all take the same slice parameters:

| Param | Meaning |
|---|---|
| `since`, `until` | ISO-8601 (`2026-12-07T14:00:00`), or relative `-<n>m`, `-<n>h`, `-<n>d` (`since=-2h`). |
| `window` | Preset: `today` (= last 24 h, not since midnight), `2d`, `1w`, `2w`, `1m`, `all`. Can't be combined with `since`/`until`. |
| `as_of` | Point-in-time view. |
| `collection` | `73a46e6e-…`, so only agent sessions are included. |
| `domain` | Taxonomy prefix, e.g. `software/frontend`. |
| `order` | `asc` or `desc`. `limit` and `offset` page through the results. |

A sliced list responds with `{"documents": [...], "scope": {...}}` (unsliced: a bare list).

**What time is filtered on (important):** a document's `metadata.occurred_at` if it has one,
otherwise its ingest time (`created_at`). The route's docstring says `created_at`, but the code
(`orchestrator/src/pipeline/slice.py`, `_DOC_TIME`) uses `occurred_at` first. Per level:

- **Task leaves:** `occurred_at` is when the task happened. ✅ The accurate way to ask "what
  happened between X and Y".
- **Sessions:** `occurred_at` is the session's **start**. A session that started yesterday and is
  still running is *outside* a "last hour" slice, even though it's active now.
- **Agents:** no `occurred_at`, so they're sliced by ingest time, which roughly means "last updated".

**Times are UTC** and naive (no `Z`). The office is America/Chicago (UTC−6 in winter). Convert
before slicing "today" in office terms.

## Recipes

### 1. What was worked on in a window (the core query)

Slice the **leaves** by time, group them by session, then read each session's summary.

```python
import json, urllib.parse, urllib.request
from collections import defaultdict

API, WS = "http://spark-1dcc:8100", "6c6c2fae"
COLL = "73a46e6e-d77e-42a6-a162-f58bdf6e08c2"

def get(path, **params):
    q = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    req = urllib.request.Request(f"{API}{path}?{q}", headers={"X-Workspace-Id": WS})
    return json.load(urllib.request.urlopen(req, timeout=60))

def docs(**slice_params):                       # all pages of a sliced list
    out, offset = [], 0
    while True:
        page = get("/documents", collection=COLL, limit=500, offset=offset, order="asc", **slice_params)
        batch = page["documents"] if isinstance(page, dict) else page
        out += batch
        if len(batch) < 500:
            return out
        offset += 500

def level(title):                               # session | agent | task, from the title shape
    parts = title.split(" · ")
    return "session" if len(parts) == 1 else "task" if parts[-1].startswith("task ") else "agent"

# Tasks that happened in the last 3 hours, grouped by session.
active = defaultdict(list)
for d in docs(since="-3h"):
    if level(d["title"]) == "task":
        active[d["source_path"]].append(d)

# Find each active session's root document (a wider window catches sessions started earlier).
roots = {d["source_path"]: d for d in docs(window="1w") if level(d["title"]) == "session"}
for sp, tasks in active.items():
    root = roots.get(sp)
    if not root:
        continue
    full = get(f"/documents/{root['id']}", include="metadata")
    md = full["metadata"]
    wu = md.get("work_unit") or {}
    print(wu.get("key"), md["contributor"], md["lifecycle"], len(tasks), "tasks",
          md.get("pr_links"), full["content"][:200])
```

### 2. Sessions per repo or project

Group root sessions by `metadata.work_unit.key`. Most repos show up
under several sessions and contributors. That's the "what is the office building in repo X" view.
Read each session's summary, plus the agent summaries for "how".

### 3. Themes and patterns

- **Domains:** each document's `domains`. Count primary domains over a window to see what kind of
  work dominates (code review, event-driven backends, LLM orchestration…).
- **Concepts:** `GET /entities?window=today&collection=<COLL>` lists the entities in the slice.
  `GET /entities/{id}/cooccurrences?window=today` shows what a concept appears alongside.
- **Cross-repo threads:** an entity whose source documents span sessions with different
  `work_unit.key`s means two projects touching the same thing. `GET /entities/{id}` lists its
  documents.
- **Search:** `GET /search?q=retry%20logic&window=2d&collection=<COLL>` gives semantic search
  inside the slice. Leave `expand=false` (the default); `expand=true` makes an LLM call.
- **New today:** compare a `window=today` slice against `since=-8d&until=-1d`.

### 4. How the work was done

From session metadata: `subagents` / `subagent_count` (types, what each was asked to do, which task
fanned out and how wide). From the agent level: the number of sub-agents under a session, their `description` (what they
were asked to do) and `agent_type`; `spawn_depth` > 0 means fan-out. From session metadata:
`started_at` → `last_activity_at` gives the duration, and `lifecycle` says whether it's still
going. From the tasks: their count and spacing, i.e. one long focused run versus many short bursts.

### 5. How it's going

- `pr_links` on the session: concrete output.
- `lifecycle`: `ended` (wrapped up), `inactive` (gone quiet), `active`.
- Recurrence: the same `work_unit.key` with new sessions day after day.
- The session summary itself usually states the outcome ("identified …", "fixed …", "left
  open …").

### 6. Through MCP instead of HTTP

Orrery's MCP server (`noospheric-orrery`) exposes the same reads to an agent:
- `select_noosphere("6c6c2fae")`;
- `list_documents` and `get_document`;
- `search_knowledge_graph`;
- `list_entities`, `explore_domain`, `get_neighborhood`.

`create_view` makes a saved **virtual noosphere**: a named, persistent slice (time window,
domain, collection) that every read then respects. Handy for a fixed "last 24 h" lens.

## Gaps and gotchas

- **No metadata in lists.** Session, repo, contributor and PRs need one `GET /documents/{id}?include=metadata`
  per session. That's fine for tens of sessions, slow for hundreds. A small Orrery PR could add
  `include=metadata` to `GET /documents`, or a `/sessions` endpoint.
- **"Active now" isn't sliceable.** Slicing uses `occurred_at` (session start). For "active in
  the last hour", go through the leaves (recipe 1), or fetch roots and filter on
  `metadata.last_activity_at`.
- **Session and agent summaries change in place** as sessions grow: same document id, new
  content. Task leaves are append-only. A task whose text changed is soft-deleted and replaced, and
  lists only return live documents.
- **`window=today` means the last 24 hours,** not since midnight.
- **Contributors are uploader names after aliasing** (`sugi`, `harper`, `clint`, `dylan`, …). For
  a showcase, credit people by name only as bylines, never as rankings or volume.
- **`/stretches` is for transcripts (Clover).** It has nothing for this noosphere.
- **The graph endpoints** (`/graph`, `/collections/{id}/structure`) give the whole-noosphere
  structure. The structure call is large (~770 KB for the top 50 files), so prefer the document
  and entity reads above.
