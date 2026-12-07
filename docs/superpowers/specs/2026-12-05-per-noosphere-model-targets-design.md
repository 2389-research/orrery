# Per-noosphere model targets: summaries, classification and extraction

## Why

One Orrery instance (the Spark) hosts noospheres with different needs:

- the company graph and test noospheres run on the Spark's own Ollama;
- Clover Transcripts summarizes on LunaRoute (deepseek);
- the new agent-sessions noosphere (agent-tubes) should run on aibox2's RTX 4090 (vLLM), which
  benchmarked about 4.6× faster than the Spark one call at a time and 11× with 16 calls in flight.

Today a noosphere can only choose where its **summaries** go, and only between `local` (the
Spark's main backend) and `remote` (the single `SUMMARIZATION_*` endpoint, currently LunaRoute).
Classification and entity extraction always run on the main backend. So there is nowhere to
name aibox2, and an agent-sessions noosphere would still put its extraction load on the Spark.

## Decisions (agreed)

- **Same mechanism, more options.** This extends the existing per-noosphere setting. It adds no
  new framework.
- **Named targets.** `local` and `remote` keep their current meaning. `.env` can define more
  targets by name. The first one is `aibox2`, pointing at its vLLM.
- **Every kind of model work is configurable per noosphere:** summaries, classification and
  extraction.
- **Defaults are what runs today.** A noosphere with no setting stays all `local`. Clover keeps
  `remote` and deepseek for summaries. Only the new agent-sessions noosphere is set to `aibox2`,
  for all three.

## Shape

**Targets (global config, secrets stay out of the registry):**

- `local`: the main relay (`ANTHROPIC_BACKEND`, `GATEWAY_URL`, ...), as today.
- `remote`: the `SUMMARIZATION_*` relay, as today.
- Named targets: `MODEL_TARGETS=aibox2` (comma-separated). For each name `N`:
  - `MODEL_TARGET_<N>_BACKEND` (e.g. `openai`)
  - `MODEL_TARGET_<N>_GATEWAY_URL` (e.g. `http://aibox02:8000/v1`)
  - `MODEL_TARGET_<N>_API_KEY`
  - `MODEL_TARGET_<N>_MODEL` (default model for every role on this target, e.g. `gemma4:26b`)
  - optional `MODEL_TARGET_<N>_REASONING_EFFORT`, `MODEL_TARGET_<N>_TIMEOUT_SECONDS`,
    `MODEL_TARGET_<N>_CONCURRENCY` (calls in flight at once for work sent to that target; see
    "Concurrency" below)

**Per noosphere (registry entry, no secrets):**

- `model_target`: a shorthand that applies to all three roles.
- Role-specific settings override the shorthand:
  - `summarization_target` and `summarization_model` (existing, unchanged meaning);
  - `classification_target` and `classification_model`;
  - `extraction_target` and `extraction_model`.
- Precedence per role:
  - **target:** the role setting, then `model_target`, then `local`;
  - **model:** the role model, then the target's `_MODEL`, then the global
    `SUMMARIZATION_MODEL` / `CLASSIFICATION_MODEL` / `EXTRACTION_MODEL`.

**One resolver:** `resolve_model(role, settings, db_path, local_relay)` returns `(relay, model)`.
It replaces the summarization-only resolver, which stays as a thin wrapper so the existing
callers and tests keep working. It applies at the call sites that do ingestion work:

- **summaries:** the 8 worker jobs that already use the summarization route;
- **classification:** the worker's ingest jobs (meridian/tubes, ccvault, repo, sync_repo,
  tracker runs, pdf, upsert_document) and the orchestrator's upload and reclassify routes;
- **extraction:** `extract_batch`, `upsert_document`, and the orchestrator's text upload route.
  Image extraction is a vision call and is not routed (see Out of scope).

The orchestrator gets a byte-identical mirror of the resolver, with a check in
`test_schema_mirror.py`, the same pattern as `classifier.py` and `silo.py`.

**Setting it:** `PUT /workspaces/{id}/models`, body
`{"model_target"?, "summarization": {target, model}?, "classification": {...}?, "extraction": {...}?}`.
It rejects a target that isn't configured (400, naming the configured ones).
`PUT /workspaces/{id}/summarization` keeps working as before.

## Failure behaviour

- A noosphere names a target that isn't configured, or whose relay can't be built: fall back to
  `local` with a warning, the way remote summarization does today. Work is never dropped.
- A configured target is down (aibox2 rebooting): calls fail and jobs retry, as they do today.
  There is no automatic failover to another target in this change.

## Out of scope

- Vision calls stay on their current relay: PDF page descriptions, image extraction and image
  uploads. aibox2's vLLM runs with vision disabled. (Decided during implementation.)
- Spec simmering, the judge board, spec evaluation, the normalization judge and search query
  expansion stay on their current relays. (Commentary and stretch facets go through the
  summarization route, so they follow the noosphere's summarization target.) They're tuning and UI features, not
  ingestion.
- Automatic failover between targets.
- Running more than one worker.

## Concurrency

A GPU server like aibox2's vLLM only batches requests that are in flight together, and the
worker used to await every call one at a time. Independent calls now run up to a limit taken
from where they go (`worker/src/llm_concurrency.py`):

- a relay built for a named target uses that target's `_CONCURRENCY`;
- any other relay (`local`, `remote`, or a target without the setting) uses `LLM_CONCURRENCY`;
- both default to 1, which is exactly the old one-at-a-time behaviour.

So pointing the agent-sessions noosphere at aibox2 with `_CONCURRENCY=16` doesn't change how
hard any other noosphere's work hits the Spark's Ollama.

What overlaps: a session's section summaries and its per-agent rollups (new sessions and
incremental re-derives), and batch extraction, which prefetches a window of chunk
extractions and then runs the unchanged sequential resolve/write pass against the responses,
so database writes happen in the same order with the same inputs as a serial run.
Classification and the session rollup stay one call each. Sessions themselves are still
processed one after another.

## Rollout on the Spark

1. Make aibox2's vLLM a service: restart policy, an API key, and about 0.85 of GPU memory
   because the card is shared.
2. In the Spark's `.env`, add `MODEL_TARGETS=aibox2` and its URL, key and model. Map `aibox02`
   in the override's `extra_hosts`, since containers don't resolve tailnet names.
3. Create the agent-sessions noosphere and `PUT .../models {"model_target": "aibox2"}`.
4. Register its agent-tubes watched source at `cadence_hours: 0.25` (every 15 minutes,
   configurable per source).

Nothing changes for existing noospheres.
