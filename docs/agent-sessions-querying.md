# Querying the agent tubes sessions noosphere

For anyone building on Orrery's view of the office's agent work (Claude Code, Codex, pi sessions),
for example an office showcase. The concrete host, noosphere id and collection id for a
deployment live in its ops repo (for the office display: orrery-office-display), not here.

## Where it is

| | |
|---|---|
| API | `http://<orrery-host>:8100`. The same API is behind the web UI's `/api` on `:3100`. Local mode has no auth, so keep it on a private network. |
| Noosphere | The noosphere the agent-tubes source writes into. Send `X-Workspace-Id: <workspace-id>` on every call. |
| Collection | Its one collection of kind `tubes` ("Agent sessions", provenance `agent_report`). Find its id with `GET /collections`. |
| Freshness | Updated every 15 min from the agent-tubes lake, plus entity extraction after each pass. Typical lag: 15–20 min. |
| Coverage | From the source's first pass (by default 48 h back), then continuous. |
| Viewer | `http://<orrery-host>:3100/n/<workspace-id>/orrery` |

## The data model: three levels per session

Every session becomes a small tree. All three levels are documents with `content_type =
"session_intent"`, and all share the session's `source_path` (`meridian:tubes:<uploader>@<host>/<session-uuid>`).

| Level | Title pattern | What `content` is | Use it for |
|---|---|---|---|
| **Session** (root group) | `Session 01a25145 — doorbell-app` | A neutral multi-paragraph summary of the whole session: goal, approach, outcome. Rewritten in place as the session grows. | **The main unit for a showcase.** |
| **Agent** (group under the session) | `Session e786cff3 — web-app · main` (or `· <subagent>`) | A summary of one agent's part: the main agent, or a sub-agent it spawned. | How the work was done: fan-out, sub-agents. |
| **Task** (leaf) | `Session 9f45d8b4 — web-app · main · task 46` (`· phase N` when a big task is split) | One task: a user prompt and what the agent did. See the privacy note. | Precise timing and what happened in a time window. |

> **Privacy: read before using task leaves.** Leaves with `metadata.unit = "extractive"` hold the
> user's prompt and the agent's reply nearly verbatim (`Asked: … / Agent: …`). Treat leaf **text** as
> private: use leaves for *timing and grouping*, and take everything you display from the session
> and agent summaries, which are neutral rewrites.

### Metadata (`GET /documents/{id}?include=metadata`)

List responses carry only `facets.work_unit` (enough to group by repo); everything else below
needs one fetch per document.

**Session level**

```json
{
  "session_key": "tubes:<uploader>@<host>/<session-uuid>",
  "contributor": "alex",                // the uploader's name, after the source's `aliases`
  "cwd": "/home/alex/src/doorbell-app",
  "git_branch": null,
  "lifecycle": "active",                // active | inactive | ended
  "started_at": "2026-12-07T16:11:51.859000Z",
  "last_activity_at": "2026-12-07T16:30:06.429000Z",
  "occurred_at": "2026-12-07 16:11:51", // = start; this is what time slicing uses
  "pr_links": [],                       // PR URLs seen in the session
  "subagent_count": 2,                  // sub-agents spawned in the session (any agent type)
  "subagents": [                        // first 200, by start time
    {"agent_id": "a55b14fa28db152c8", "agent_type": "general-purpose",
     "description": "Spec review: data and stores", "parent_agent_id": "main",
     "spawn_depth": 1, "task": 0, "started_at": "2026-12-05 13:58:06", "ended_at": "2026-12-05 14:00:07"}
  ],
  "work_unit": {"key": "github.com/2389-research/orrery", "keys": [...],
                "units": [{"key": "...", "source": "git_remote", "repo_remote": "github.com/2389-research/orrery",
                           "repo_name": "orrery", "repo_root": "...", "git_branch": "main", "pr_links": [], ...}]}
}
```

`work_unit` is how a session maps to a **repo or project**. `work_unit.key` is the stable project
key: the git remote when there is one (`source: "git_remote"`, e.g. `github.com/2389-research/orrery`),
otherwise the folder name (`source: "folder"`, e.g. `doorbell-app`). `units[].repo_name` and
`repo_remote` name the repo.

**Agent level:** `agent_id` (`main` or a sub-agent id), `agent_type`, `description` (the task the
parent gave a sub-agent), `spawn_depth`, `parent_tool_use_id`, `work_unit`. **No `occurred_at`.**

**Task leaf:** `agent_id`, `task` (0-based; titles say task N+1), `phase`, `prompt` (truncated, private), `occurred_at`,
`ended_at`, `unit` (`extractive` for verbatim tasks), and `subagents` (ids of the sub-agents this
task spawned, or null).

**Sub-agents** (orrery#149 and later): `agent_type` and `description` come from Claude Code's Task
call (Explore, general-purpose, code reviewers…); pi and Codex report neither. `task` is the
parent's task that spawned it (0-based; by the spawn call, else by time; none for a sub-agent of a
sub-agent). The list keeps the earliest 200 by start time; `subagent_count` is the full count. `parent_agent_id: null` means the
parent couldn't be resolved. Counting sub-agents active in a window: those whose
`started_at`–`ended_at` overlaps it (end = last recorded line). Tools that launch each worker as
its own pi run (`pirun-*` sessions) show those runs as separate sessions, not as sub-agents.

Every document also has `domains` (taxonomy paths such as `software/dev-process/code-review`) in
list responses, and `entities` (extracted concepts, tools, repos, people) from `GET /documents/{id}`.

## Slicing by time

`GET /documents`, `GET /search` and `GET /entities` all take the same slice parameters:

| Param | Meaning |
|---|---|
| `since`, `until` | ISO-8601 (`2026-12-07T14:00:00`), or relative `-<n>m`, `-<n>h`, `-<n>d` (`since=-2h`). |
| `window` | Preset: `today` (= last 24 h, not since midnight), `2d`, `1w`, `2w`, `1m`, `all`. Can't be combined with `since`/`until`. |
| `as_of` | Point-in-time view. |
| `collection` | The `tubes` collection's id, so only agent sessions are included. |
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

API, WS = "http://<orrery-host>:8100", "<workspace-id>"
COLL = "<tubes-collection-id>"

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
    parts = title.split(" · ")                  # a split task ends "· task N · phase M"
    return "session" if len(parts) == 1 else "task" if any(p.startswith("task ") for p in parts) else "agent"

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
- `select_noosphere("<workspace-id>")`;
- `list_documents` and `get_document`;
- `search_knowledge_graph`;
- `list_entities`, `explore_domain`, `get_neighborhood`.

`create_view` makes a saved **virtual noosphere**: a named, persistent slice (time window,
domain, collection) that every read then respects. Handy for a fixed "last 24 h" lens.

## Gaps and gotchas

- **Most metadata isn't in lists.** Lists carry `facets.work_unit`; contributor, timing, PRs and
  sub-agents need one `GET /documents/{id}?include=metadata` per session. That's fine for tens of
  sessions, slow for hundreds; a small Orrery change could add `include=metadata` to the list.
- **"Active now" isn't sliceable.** Slicing uses `occurred_at` (session start). For "active in
  the last hour", go through the leaves (recipe 1), or fetch roots and filter on
  `metadata.last_activity_at`.
- **Session and agent summaries change in place** as sessions grow: same document id, new
  content. Task leaves keep their text (a task whose text changed is soft-deleted and replaced), but
  their metadata is updated in place when a sub-agent they spawned is linked later. Lists only
  return live documents.
- **`window=today` means the last 24 hours,** not since midnight.
- **Contributors are uploader names after aliasing** (set by the source's `aliases`). For
  a showcase, credit people by name only as bylines, never as rankings or volume.
- **`/stretches` is for transcripts (Clover).** It has nothing for this noosphere.
- **The graph endpoints** (`/graph`, `/collections/{id}/structure`) give the whole-noosphere
  structure. The structure call is large (~770 KB for the top 50 files), so prefer the document
  and entity reads above.
