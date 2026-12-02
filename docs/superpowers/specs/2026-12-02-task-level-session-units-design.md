# Task-level session units and when-it-happened time slicing

## Why

We want a broad view of what the people and agents across the org are working on, built from
code sessions in the agent-tubes lake (Claude Code, Codex, pi). Meridian assembles the sessions
(meridian#2), and Orrery ingests them through `/ingest/meridian`. Consumers, Cuttings/Ikebana
style, work from the aggregated summaries and drill down when they need to.

There were two problems at org volume:

1. **Cost and coherence.** `ingest_meridian` summarizes every ~3,000-character run of every agent,
   main and subagents alike. For 48 hours of the org's sessions that is about 11,300 summary calls,
   and the cuts land in the middle of a task.
2. **Time.** Slices filter on `documents.created_at`, which is when Orrery ingested the document.
   Lake bundles arrive up to about a week late, and a backfill stamps everything with today's date,
   so "what happened on Nov 30" can't be answered.

## Decisions

- **Ingest stays neutral.** Each level is a neutral summary of what happened, the same as codesum,
  tracksum and the existing session prompts. Status, open threads, and person×day or workstream
  views are later aggregations by consumers. They are not part of ingest.
- **Task-level units** (`segmentation: "task"` on `POST /ingest/meridian`; the default stays
  `"segment"`):
  - A unit is one human-prompted task of a root agent: a prompt and the work up to the next prompt.
  - Throwaway prompts ("yes", "continue", ...) fold into the task before them.
  - A task over 12,000 characters splits into ordered phases.
  - A tiny task (under 2,500 characters) gets an extractive summary, the prompt plus the final
    reply, with no model call.
  - Subagents linked to a parent are not units. The parent's own records already carry the spawn
    brief and the returned result, and the full transcript stays in Meridian for drill-down.
    Unlinked agents (no resolvable parent) are roots and get units.
  - Leaf metadata: `task`, `phase`, `prompt`, `occurred_at`, `ended_at`, and
    `unit: summary | extractive`.
- **`occurred_at` in metadata, not a new column.**
  - Slices filter on `COALESCE(json_extract(metadata,'$.occurred_at'), created_at)`.
  - Session ingest writes `occurred_at` in `created_at`'s format (`YYYY-MM-DD HH:MM:SS`, UTC) on
    task leaves and session groups.
  - Documents without the key behave as before. There is no schema change and no backfill, and any
    ingest flow can opt in by writing the key.
- **Meridian `parse_error` records render as nothing**, the same as `isMeta` lines.

## Measured

On a 15-session sample of the org's last 48 hours (three people; Claude, Codex and pi):

| | Section calls |
|---|---|
| 3,000-character runs | 1,045 |
| Task-level units | 328 |

Across all 48 hours, it drops from 11,278 to 1,932.

The sample ingested in 56 minutes on gemma4:26b with no retries. The session summaries read as
accurate work logs. A 2-hour `occurred_at` window returned 34 task documents across three people,
and a search connected a related problem across two people's sessions.

## Left to the builder / later

- A task-group level between phases and the agent rollup. Today the phases of one task are sibling
  leaves.
- Treating automated prompts (agent-to-agent wakes) differently from human ones.
- An index on `json_extract(metadata,'$.occurred_at')` if a large noosphere needs one.
