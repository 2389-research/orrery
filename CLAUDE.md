# CLAUDE.md — Noospheric Orrery

Instructions for AI agents (Claude Code, etc.) working on this codebase.

## What This Project Is

An adaptive knowledge graph pipeline. Documents go in → the system classifies them into domains, simmers extraction specs via iterative LLM refinement, extracts entities, normalizes them, and visualizes the result as an interactive galaxy map.

Three services: orchestrator (FastAPI REST API), worker (background job processor), frontend (Next.js).

## Project Structure

```
orchestrator/
  src/
    main.py          — FastAPI app, CORS, router registration
    config.py        — Settings from env vars (AWS keys, model IDs, thresholds)
    db.py            — SQLite schema (init_db) + get_connection (WAL mode)
    models.py        — Pydantic request/response models
    routes/          — One file per route group
      ingest.py      — POST /ingest, POST /ingest/directory (the main pipeline entry point)
      documents.py   — GET /documents, GET /documents/{id}
      reader.py      — GET /documents/{id}/reader (entity spans for highlighted view)
      domains.py     — GET /domains
      entities.py    — GET /entities, GET /entities/{id}, GET /entities/{id}/cooccurrences
      jobs.py        — GET /jobs, GET /jobs/{id}/iterations
      simmer.py      — POST /simmer/general, POST /simmer/{domain_path}
      stats.py       — GET /stats
      normalize.py   — POST /normalize, GET /normalize/summary, GET /normalize/review
      subdomains.py  — POST /discover-subdomains
      graph.py       — GET /graph (cosmic_data_v4 format for the viz iframe)
    pipeline/        — Pure functions, no FastAPI coupling
      chunker.py     — Split document into fixed-size chunks
      excerpt.py     — Build adaptive excerpt for classification
      classifier.py  — Call Sonnet to classify document into domains
                       (MIRRORED in worker/src/classifier.py — see Taxonomy below)
      taxonomy.py    — Loader for specs/taxonomy.json, the ONE authored taxonomy
      domain_normalizer.py — Assign/normalize domains after classification
      extractor.py   — Call Haiku with a spec to extract entities from chunks
      normalizer.py  — Per-entity normalization (merge_map check → insert)
      embedding_normalizer.py — Batch normalization (embed → cluster → LLM review)
      cooccurrence.py — Compute co-occurrence edges from chunk→entity map
      subdomain_discovery.py — Find subdomains from extracted content

worker/
  src/
    main.py          — Poll loop: picks jobs every 5s, dispatches to handlers
    config.py        — Same env vars as orchestrator
    db.py            — Shared schema (identical to orchestrator/src/db.py)
    normalizer.py    — Entity normalization used during batch extraction
    jobs/
      runner.py      — pick_next_job, mark_job_running/completed/failed
      simmer_general.py — Run golden set + extraction spec simmering for general spec
      simmer_domain.py  — Same but for a specific domain
      extract_batch.py  — Run a spec against all docs in scope
      ingest_repo.py    — Summarize a git repo (codesum) into code_intent docs
      ingest_tracker_runs.py — Same shape via tracksum; a tracker run IS a collection
      normalization_judge.py — IDLE-ONLY advisory judge over the review backlog. Runs
                        only when no real job ran that pass: on a local model it would
                        otherwise contend with extraction for the same GPU, and it is
                        never the urgent work. `advise` by default — it writes verdicts,
                        a human resolves. Temperature is deliberately NOT 0 (greedy
                        decoding loops on a bad generation and never terminates).

frontend/
  src/
    app/             — Next.js App Router pages
      page.tsx       — /  (upload page)
      pipeline/      — /pipeline
      entities/      — /entities
      viz/           — /viz (iframe + postMessage cosmic viz)
      simmer/[id]/   — /simmer/{id} (simmer job detail)
      extraction/[id]/ — /extraction/{id} (batch extraction detail)
    components/      — Shared UI components
    lib/
      api.ts         — All fetch calls to the orchestrator
      types.ts       — TypeScript types
  public/
    cosmic-viz.html  — Self-contained Canvas2D galaxy visualization (DO NOT split into modules)
```

## Data Lives Outside the Repo

All persistent data is at `~/orrery-data/`:
- `~/orrery-data/orrery.db` — SQLite database
- `~/orrery-data/documents/` — uploaded file copies
- `~/orrery-data/specs/` — simmered spec files

In Docker, this maps to the `orrery-data` volume mounted at `/data`.

## Starting the Services

### Local Mode (SQLite, no cloud dependencies)

```bash
# Docker (recommended):
docker compose up
# NOTE: this Mac has only the standalone `docker-compose` binary (no `docker compose`
# v2 subcommand — `docker compose -f …` fails with "unknown shorthand flag: 'f'").
# Use `docker-compose` (hyphenated) here. The Mac-local stack is both files:
#   docker-compose -f docker-compose.yml -f docker-compose.ollama.yml up -d --build

# Requires: .env file with LLM credentials (ANTHROPIC_BACKEND, AWS_ACCESS_KEY, etc.)
# Data persists at ./data/ on the host filesystem
# Ports: orchestrator → 8100, frontend → 3100
# Auth: noop (no sign-in required)
# Workspaces: multi-workspace via separate SQLite files
```

### Without Docker (native dev)

```bash
# Orchestrator
cd orchestrator && pip install -e . && uvicorn src.main:app --reload --port 8000

# Worker (separate terminal)
source /tmp/run-orchestrator.sh
cd worker && python -m src.main

# Frontend (separate terminal)
cd frontend && NEXT_PUBLIC_AUTH_MODE=noop BACKEND_URL=http://localhost:8000 npm run dev
```

The frontend uses `BACKEND_URL` for the Next.js API rewrite proxy. In Docker, it's set to the orchestrator service URL.

## Key Patterns

### All Claude API Calls Go Through orrery-relay

Never instantiate Anthropic clients directly. Always use the `Relay` class from `orrery-relay`:

```python
from orrery_relay import Relay

relay = Relay.from_settings(settings)
response = await relay.complete(
    model="claude-sonnet-4-6",
    messages=[{"role": "user", "content": "..."}],
    max_tokens=1024,
)
text = response.text
```

The relay supports four backends controlled by `ANTHROPIC_BACKEND` env var:
- `gateway` (default): Direct Anthropic API or proxy at `GATEWAY_URL`
- `bedrock`: AWS Bedrock with `AWS_ACCESS_KEY`/`AWS_SECRET_KEY`
- `ollama`: Local models via Ollama at `OLLAMA_URL` (default `http://localhost:11434`)
- `openai`: any OpenAI-compatible Chat Completions endpoint (LunaRoute, OpenRouter, vLLM, OpenAI). `GATEWAY_URL` includes `/v1`; the key comes from `GATEWAY_API_KEY`.
  - Main relay knobs: `REASONING_EFFORT` (e.g. `none`), `RELAY_TIMEOUT_SECONDS` (empty/0 = unset = backend default).
  - Summarization relay: `SUMMARIZATION_BACKEND`, `SUMMARIZATION_GATEWAY_URL`/`_API_KEY`, `SUMMARIZATION_REASONING_EFFORT`, `SUMMARIZATION_TIMEOUT_SECONDS`.
  - Timeouts apply to the `openai` backend only. An empty numeric env var means "use the default".
  - Caveats: verified against LunaRoute only. api.openai.com's reasoning models need `max_completion_tokens` (not `max_tokens`) and reject `temperature`, so they are not supported as-is. Setting the main backend to `openai` does not cover the dormant simmer-sdk image-simmer path (#132).

The `orrery-relay` package lives at `packages/orrery-relay/` and is a dependency of both orchestrator and worker via `[tool.uv.sources]` path reference.

### Model Names

Use friendly model names everywhere in config and code:
```text
# Cloud (Bedrock/Gateway)
claude-sonnet-4-6
claude-haiku-4-5
claude-opus-4-6

# Local (Ollama) — set CLASSIFICATION_MODEL and EXTRACTION_MODEL in .env
gemma4:26b      # classification, judging, generation (MoE, 4B active)
gemma4:e4b      # extraction, clerk (8B dense, good at structured output)
```

`SUMMARIZATION_MODEL` (`settings.summarization_model`) is the model for summaries and generation: codesum/tracksum, meridian/ccvault segment + rollup, stretch facets, and commentary. It defaults to `CLASSIFICATION_MODEL` when unset. Entity extraction stays on `EXTRACTION_MODEL`. A source-scan test (`worker/tests/test_summarization_model_routing.py`) enforces the split.

### Per-noosphere model targets

Each noosphere can choose where its **summaries**, **classification** and **extraction** run
(`worker/src/model_targets.py`, mirrored byte-identical in `orchestrator/src/pipeline/`).

- **Targets.** `local` means the main relay and global models: the default, today's behaviour.
  `remote` means the `SUMMARIZATION_*` relay. Named targets come from `MODEL_TARGETS=aibox2,...`,
  with `MODEL_TARGET_<N>_BACKEND`, `_GATEWAY_URL`, `_API_KEY` and `_MODEL`, plus optional
  `_REASONING_EFFORT`, `_TIMEOUT_SECONDS` and `_CONCURRENCY`. URLs and keys live only in the
  environment, never in the registry.
- **Concurrency follows the target** (`worker/src/llm_concurrency.py`). Section summaries,
  agent rollups and batch extraction run up to `_CONCURRENCY` calls at once on a named target;
  every other relay uses `LLM_CONCURRENCY`; both default to 1 (the old serial behaviour). A
  noosphere on aibox2 therefore can't flood the local Ollama. Extraction prefetches responses
  and keeps its database writes sequential and in the serial order; don't parallelize the
  writes.
- **Per noosphere,** in the registry, set with `PUT /workspaces/{id}/models`:
  - `model_target` covers all three roles;
  - `summarization_target`, `classification_target` and `extraction_target` override it, each with
    an optional `*_model`.
  - **Model precedence:** the role's model, then the target's `_MODEL`, then the global model.
  - `PUT /workspaces/{id}/summarization` still works.
- **Fallback.** An unknown or unbuildable target runs locally with a warning, logged once per
  workspace, role and target; work is never dropped.
- **Fallback target, per noosphere.** `fallback_target` (optional `fallback_model`, which applies
  to every role; set with `PUT /workspaces/{id}/models`) catches a target that's failing: a call
  that errors or returns nothing runs on the fallback. Only outage-type failures (timeout,
  connection error, 429, 5xx) put that target + model in cooldown for
  `MODEL_FALLBACK_COOLDOWN_SECONDS` (300), process-wide; a 400/404 or empty answer falls back
  for that call only, so one noosphere's bad model name can't reroute another's traffic. No
  wall-clock cutoff by default (`MODEL_FALLBACK_AFTER_SECONDS` empty/0): the target's relay
  timeout decides, so a healthy-but-slow call isn't redone on the local GPU. `complete_sync`
  (codesum, tracksum) falls back too. During cooldown, concurrency follows the fallback.
  Clover uses `remote` (LunaRoute) with `fallback_target: local`. Unset = no fallback.
- **Named targets must be complete.** One missing `_BACKEND`, `_GATEWAY_URL` or `_MODEL`, or
  naming an unknown backend, is skipped at load. Otherwise the local model names would be sent
  to it.
- **`remote` means the same everywhere.** It is one relay per process, built from the
  `SUMMARIZATION_*` env, and both the worker and the orchestrator's upload path use it.
- **Summarization covers more than session summaries.** Everything that goes through
  `resolve_summarization` follows the noosphere's summarization target, including the
  `model_target` shorthand: codesum/tracksum, meridian/ccvault/tubes summaries, stretch facets,
  and screensaver commentary.
- **`remote` for classification or extraction needs an explicit model.** The PUT endpoint
  rejects it otherwise, since the global (local) model names would be sent to the remote relay.
- **Session ingest callers must pass `classify_relay`** to `ingest_meridian._process_session`,
  where it's a required keyword. When the tubes source (#144) merges, `sync_tubes` must resolve
  `("classification", ...)` and pass it.
- **Not routed:**
  - vision calls (PDF page descriptions, image extraction, image uploads), because aibox2's vLLM
    runs with vision disabled;
  - simmer, the judges, spec evaluation, search expansion and subdomain discovery.

The relay handles translation to Bedrock inference profile IDs when running in bedrock mode. For ollama and openai, model names are passed through as-is. Check `packages/orrery-relay/src/orrery_relay/backends.py` for the current mapping.

### Two Deployment Tiers

| Tier | Backend | Models | Embeddings |
|------|---------|--------|------------|
| Local with API | `bedrock` or `gateway` | Sonnet/Haiku | sentence-transformers |
| Fully local | `ollama` | gemma4:26b/e4b | sentence-transformers |

Auth is always noop (no sign-in required). Data is stored in SQLite.

Simmer jobs read `CLASSIFICATION_MODEL` for judge/generator and `EXTRACTION_MODEL` for clerk/extraction. All model references come from config — no hardcoded model names in the pipeline code.

### ⚠️ Simmer pipeline — READ THE THEORY BEFORE TOUCHING IT

The golden-set and extraction-spec refinement is a **simmer loop** — an RL-style iterative
refinement process. Its stages (**generate → evaluate → judge → reflect**, driven by an **ASI** =
the single highest-leverage fix) are **NOT incidental structure**. Each stage prevents a specific,
documented failure. Agents repeatedly try to "simplify" this by collapsing stages without
understanding why they exist — and reintroduce the exact failures the design prevents. **Do not.**

**Read before modifying / removing / merging / "simplifying" any stage:**
- Blog (the *why*, with a worked example of score inflation): https://2389.ai/posts/simmer-skill/
- simmer-sdk repo: https://github.com/2389-research/simmer-sdk
- simmer-sdk README: `simmer-sdk/README.md`
- Canonical process spec: `simmer-sdk/docs/spec.md`
- Local-model decomposition guide: `simmer-sdk/docs/local-models-guide.md`
- Judge definition (what an ASI is, scoring, calibration): `simmer-sdk/src/simmer_sdk/skill_reference/judge.md`
  — our judge **loads this skill at runtime** via `build_judge_prompt`, so it is the live contract, not just docs.

**Invariants this implementation MUST preserve** (enforced by `worker/tests/test_simmer_core.py`):
1. The **judge** is a stage distinct from the generator — never merge them. (Merging them was the #27 regression.)
2. **Context discipline:** the generator is steered by the **ASI only** — never the raw scores or evaluator output.
3. The judge is **calibrated** against the iteration-0 seed + its scores (without it, scores inflate while quality stagnates).
4. The **evaluator (F1) FEEDS the judge**, it does not replace it.
5. The judge prompt is built from the simmer-sdk **judge skill** (`build_judge_prompt`), NOT a hand-rolled bare prompt (a bare prompt drops the ASI definition → empty/garbage ASIs).
6. **Reflect** is kept: best-so-far + regression tracking; every iteration recorded to `simmer_iterations`.

**Orrery's adaptation (why this differs from stock simmer-sdk — do not "fix" it back):** simmer-sdk's
`refine()` runs these stages as **agentic `ClaudeSDKClient` loops**. Local models (gemma4) stall in
agentic loops, so orrery runs every stage as a **bounded, non-agentic relay call**
(`worker/src/jobs/simmer_core.py`: `simmer_loop` + `relay_judge`), with `think:false` (reasoning
models otherwise emit only thinking and empty the answer). Re-agentifying these stages "to match the
SDK" reintroduces the stalls.

**Case study — #27:** a "decomposition" PR deleted the judge entirely (golden phase became a bare map
with no evaluation). Recovery required re-deriving the whole process from the spec + judge skill
(commits `9829613..a9037e0`). If you're removing a stage to "simplify," you are likely repeating #27.

### simmer-sdk dependency

The worker does **not** call `refine()` (the agentic loop). It runs the decomposed loop in
`worker/src/jobs/simmer_core.py` and reuses simmer-sdk only for the **judge contract** —
`build_judge_prompt` (loads the judge skill) and `parse_judge_output`. simmer-sdk is an internal dependency:
- **Repo**: `https://github.com/2389-research/simmer-sdk`
- **Docker**: clone alongside, then `cp -r simmer-sdk/ worker/simmer-sdk/` before `docker compose build`
- **Local dev**: `git clone https://github.com/2389-research/simmer-sdk.git && pip install -e simmer-sdk/`

### Worker lanes (more than one worker)

One worker runs one job at a time, round-robin across noospheres. A second worker can take some
noospheres off it: `WORKER_WORKSPACES=<id>[,<id>]` on the extra worker, and
`WORKER_EXCLUDE_WORKSPACES=<same ids>` on the main one (`worker/src/main.py:worker_dbs`). Put
these in each service's `environment:`, never the shared `.env`: a worker that both includes and
excludes a noosphere refuses to start (`check_lanes`), and a WORKER_WORKSPACES id with no database
is warned about.

- **One list drives the loop.** Job pick-up, the source and judge sweeps, and commentary all read
  the lane's list, so two lanes never run, schedule or judge each other's work.
- **Claims and restarts are per worker.** Give each worker its own `WORKER_NAME` (default
  `worker`). A claim records it in `jobs.claimed_by` and only succeeds on a still-queued row, so a
  job never runs twice. At startup a worker fails only its own leftover `running` jobs (plus
  unlabelled ones from before #147), so a restart can't fail another worker's job even if lanes
  overlap by mistake.
- **Idle-only background work is idle per worker.** The normalization judge and commentary run
  when *that* worker had no job, not when the box is idle. Lanes pay off when the work waits on
  other machines (aibox2, LunaRoute). A lane whose jobs run off-box can leave them on; otherwise
  set `NORMALIZATION_JUDGE_MODE=off` and `COMMENTARY_SWEEP_ENABLED=false` on the extra worker so
  it doesn't run them on the local GPU while the main worker is extracting.
- The legacy flat database (`DB_PATH` itself) has no id: only the main (no-include) worker serves it.

### SQLite WAL Mode

Both orchestrator and worker write concurrently. Every connection opens with WAL plus
a busy timeout, and **the two processes deliberately use different timeouts**:

```python
conn.execute("PRAGMA journal_mode=WAL")
conn.execute("PRAGMA busy_timeout=30000")   # orchestrator
conn.execute("PRAGMA busy_timeout=5000")    # worker
```

The orchestrator serves HTTP requests while contending with the worker's long write
transactions, so it waits longer rather than failing a user request with
`database is locked`. The worker is a background loop that can retry on the next poll,
so it fails fast instead of holding a connection. Don't "unify" these to one number —
the asymmetry is the point.

Both come from `get_connection()` in `db.py` — always use that, never open SQLite
directly, and don't re-specify the PRAGMAs at the call site.

**Known gap:** `PRAGMA foreign_keys` is left at SQLite's default (OFF), so the
`REFERENCES` clauses throughout the schema are documentation rather than enforcement.
Turning it on is worth doing, but it is a repo-wide behavioural change — existing
insert orders and delete paths would start failing — so it needs its own change with a
full pass over those paths, not a quiet flip alongside unrelated work.

### Domain Spec Cascade

When a document is ingested, the pipeline walks up the domain tree and applies every spec that exists at any ancestor level. A doc in `business/product_development/strategy` gets the `strategy` spec, then the `product_development` spec, then the `business` spec (deepest first). This is in `ingest.py` under the "cascade through domain specs" comment.

### Taxonomy — one authored source, two consumers, two copies

`orchestrator/specs/taxonomy.json` is the single authored domain vocabulary
(`region/category/topic`, spanning software + business + product + operations + people
+ research). Two things derive from it, and they must not diverge: the classifier's
**REFERENCE VOCABULARY** block (`reference_vocab_text()`) and the UMAP layout
**anchors** (`anchor_paths()`). Anchoring on paths the classifier never emits leaves
real domains with no nearby anchor, so both read the same file.

Two mechanical duplications exist on purpose, because neither process imports the
other's package:

- **`worker/src/taxonomy.py`** mirrors `orchestrator/src/pipeline/taxonomy.py`. The
  worker image bundles the JSON (`Dockerfile` COPYs it to `/app/worker/taxonomy.json`);
  in dev/tests it falls back to reading the orchestrator's copy. Either way there is
  one authored file.
- **`worker/src/classifier.py`** must stay **byte-identical below its ABOUTME header**
  to `orchestrator/src/pipeline/classifier.py`. Both classify into the SAME taxonomy —
  the worker during repo/run ingest, the orchestrator during document upload — so a
  one-sided prompt edit means identical content gets different domains depending on
  which door it came in through, which breaks the premise that equivalent content
  merges into one node. Enforced by `orchestrator/tests/test_schema_mirror.py`
  (which, like the `db.py` half, must run **natively**).

**Prompt caching:** the classifier prompt is split so the static half (instructions +
reference vocabulary) is sent as a `cache_control: ephemeral` block. The breakpoint sits
*before* the existing-taxonomy block on purpose — that grows as the graph fills in, so
including it would miss the cache on every call. `RelayResponse.cache_read_input_tokens`
is how you confirm hits.

**Local models — `num_ctx` is a CAP, not a floor.** With `num_ctx` unset, current Ollama
sizes the context to the prompt (measured: a 15k-token prompt counted in full). Passing a
value *below* the prompt is what causes damage: **Ollama truncates from the LEFT and
reports nothing** — at `num_ctx=4096` a 5,160-token prompt was counted as 2,051,
discarding the instructions and vocabulary from the head, and the model returned
schema-valid nonsense (a placeholder domain parroted from the surviving tail, 74
"secondary" domains where the truncated instruction had asked for 0-3). So when you set
`ollama_options={"num_ctx": …}`, it must stay comfortably above the largest prompt that
call site can build. It is set at all for portability — older Ollama releases default to
2048/4096 instead of auto-sizing.

**One pinned `num_ctx` for every client of an Ollama server.** The relay pins ONE
`num_ctx` (`OLLAMA_NUM_CTX`, default 32768) and sends `keep_alive` (`OLLAMA_KEEP_ALIVE`,
default 30m) on every Ollama call. Ollama sizes the KV cache at load, so any change in
`num_ctx` between requests forces a full model reload — and reloads are per Ollama
server + model, across ALL its clients (orchestrator, worker, any CLI), so the value must
be identical across them; the shared `.env` keeps the compose services consistent.
Measured on the Spark, a 189-token extraction took 12.7s on a reload versus 1.8s without
one. Per-call `num_ctx` values (the classifier's 16384, tracksum's 8192) act as
**floors** (`max(pin, caller)`). If something needs a bigger context, raise
`OLLAMA_NUM_CTX` rather than pinning a larger per-call value (an oversized caller value
still wins, but logs a warning because it re-triggers reloads). The server-wide
`OLLAMA_CONTEXT_LENGTH` isn't enough on its own: a per-request `num_ctx` overrides it.
Convention: empty = default; `OLLAMA_NUM_CTX=0` disables pinning. `OLLAMA_KEEP_ALIVE`
intentionally shares the Ollama server's env name AND format (a duration string like
`30m`, or seconds as a number; negative = forever; `0` = unload immediately), and numeric
values go out as JSON numbers because Ollama rejects numeric strings. On small-memory
hosts lower `OLLAMA_NUM_CTX` (two resident models each hold a 32k KV cache), but never
below the largest prompt (the classifier needs ~16k).

Ollama-only kwargs (`ollama_options`, `format`) are stripped in `Relay.complete` /
`complete_sync` before an Anthropic SDK call, since `messages.create()` raises on unknown
keywords — so a caller can pass them unconditionally without knowing the backend.

**⚠️ On Ollama, always go through the native `/api/chat` path (`_complete_ollama` /
`_complete_ollama_sync`), never the Anthropic-compatible shim.** Ollama *does* serve
`/v1/messages`, so `Anthropic(base_url=OLLAMA_URL)` appears to work — but that shim
leaves **thinking enabled**. Measured on gemma4:e4b: a one-word request finishes
reasoning and emits a text block, while any substantive prompt spends the whole
`max_tokens` budget inside a `thinking` block (`stop_reason=max_tokens`) and emits **no
text block**, so `.text` is empty. Blank output, no error. Both relay paths set
`think: false` for exactly this reason. This is why `complete_sync` has an ollama branch:
orrery-codesum summarizes a repo through `complete_sync` exclusively (its traversal is
synchronous), and on the shim every file summary came back empty.

**⚠️ For reasoning models behind LunaRoute, use `backend=openai` with `reasoning_effort`,
never the `gateway` backend.** LunaRoute's Anthropic-format endpoint cannot disable a
reasoning model's thinking. Measured: thinking consumed the whole `max_tokens` budget and
the facet JSON came back truncated, so every facet was lost. The OpenAI-format endpoint
honors `reasoning_effort`.

### Entity Normalization

Normalization happens at two levels:
1. **Per-entity** (inline during ingest): `normalize_entity()` checks merge_map, inserts if new, returns canonical entity_id
2. **Batch** (via `POST /normalize`): embedding similarity clustering + LLM review for ambiguous pairs

The `normalization_review_queue` table holds pairs the system is uncertain about. Use `GET /normalize/review` + `POST /normalize/review/{id}` to resolve them.

### Per-Source Silos + Provenance (#50, #79)

Every document is scoped to a **silo** (`documents.silo_id`, resolved `source_id > collection_id
> None` by the shared `resolve_silo_id` helper — mirrored byte-identical between
`orchestrator/src/pipeline/silo.py` and `worker/src/silo.py`, enforced by
`test_schema_mirror.py`). A silo is "one source" — a `watched_sources` row (a vault, a synced
repo) or a `collections` row (a one-shot `POST /ingest/repo`/`/ingest/tracker-runs` batch).

- **Normalization is silo-scoped.** `normalize_entity()`, merge_map lookups, and canonical-entity
  dedup all filter to the document's own silo (via `silo_match()`, a `NULL`-safe SQL fragment), so
  two silos using the same name for different things (`Config` in repo A vs. repo B) land as two
  distinct entities instead of auto-merging. Cross-silo near-duplicates aren't ignored — both
  batch normalizers (orchestrator's `embedding_normalizer.py`, the worker's `normalizer.py`) file
  a `pending` merge into `graph_issues` for a human to decide, riding the existing
  corrections loop (see `docs/graph-corrections.md`'s "Cross-silo near-duplicates" section) rather
  than a new mechanism.
- **`provenance_kind`** (`neutral_summary` | `human_vault` | `agent_report` | `human_reviewed`) is
  a property of the silo, not the document — read via the `silo_kind` view
  (`documents.silo_id → silo_kind.kind`), never materialized per-row, so reclassifying a source
  later doesn't require a backfill. It is **flow-defaulted** by featurizer/source type
  (`FLOW_DEFAULT_KIND`: vault→`human_vault`, repo/tracker/codesum/tracksum→`neutral_summary`) and
  **overridable** at create time (`provenance_kind` on `POST /watched-sources` / `/ingest/repo`) or
  later by updating the silo row directly.
- **Emission gating:** an `agent_report` silo's documents are excluded from co-occurrence edge
  emission (`recompute_cooccurrence`) — an agent's own account of what it did isn't treated as
  neutral evidence of what co-occurs. Other kinds emit normally. Flipping a silo's
  `provenance_kind` takes effect on the next `recompute_cooccurrence` pass, not retroactively.
- **Read exposure:** `GET /graph` accepts `?silo=<id>` and `?kind=<provenance_kind>` filters;
  entity/document reads and the MCP tools surface `silo_id`/`kind` on nodes; the galaxy viz has a
  matching silo/kind filter control (`frontend/public/viz/`, client-side over the loaded payload).

### Graph Corrections (self-healing loop) — see `docs/graph-corrections.md`

Agents consuming the graph can propose corrections (`propose_correction` MCP write tool → `graph_issues`); an advisory model **judge** annotates each; a human approves/rejects in the `CorrectionsPanel`; approval **reversibly** edits the graph. **`docs/graph-corrections.md` is the canonical reference for how each action (invalidate · retype · rename · merge; split unbuilt) applies AND reverses — read/update it when touching this code.** Key invariants:
- **Reversible soft-delete, never hard-delete** on the corrections path. Active graph = `WHERE invalid_at IS NULL` (threaded through graph/entities/traversal reads; NOT yet search). Every apply writes an append-only `normalization_log` row (history + undo + model-vs-human calibration data).
- **Judge is advisory, human-gated** — it orders the queue, never auto-applies. Bounded non-agentic relay call (`think:false`), source-grounded, no web search. Periodic sweep (`JUDGE_SWEEP_INTERVAL_SECONDS`, default 900) + manual `POST /corrections/judge`.
- **Merge** recomputes the survivor's 1-hop co-occurrence edges (weights must combine, not double-count) and soft-deletes the loser — do NOT replace it with the naive redirect in `embedding_normalizer` (that double-counts + hard-deletes). `rollback_merge` uses the log's snapshot; undo across overlapping neighborhoods is LIFO (see the doc's ordering constraint).
- Dedup lookups (`get`/`get_by_name`) pass `include_invalid=True` so re-ingest re-attaches to an invalidated node instead of resurrecting it as a duplicate.

### Cosmic Viz is a Self-Contained HTML File

`frontend/public/cosmic-viz.html` is a single-file Canvas2D app. It communicates with the Next.js shell via `postMessage`:
- Viz → Shell: `{ type: "node_selected", nodeType, data }` when user clicks a node
- Viz → Shell: `{ type: "node_cleared" }` when user deselects
- Shell → Viz: `{ type: "panel_closed" }` when user closes the side panel

Do not try to decompose it into React components. The iframe boundary is intentional.

The viz fetches `GET /graph` from the orchestrator for data (via `NEXT_PUBLIC_API_URL` stored in a meta tag or window variable).

## CORS

The orchestrator has `allow_origins=["*"]` in development. If you tighten this, the frontend iframe and direct API calls from the viz HTML will break.

## Testing

**Orchestrator:** 11 test files, 45+ tests
```bash
cd orchestrator && pytest tests/ -v
```

**Worker:** 2 test files, 7+ tests
```bash
cd worker && pytest tests/ -v
```

Tests use `tmp_path` fixtures for SQLite isolation: the orchestrator `conftest.py` gives each test a test client plus a fresh **file-backed** DB at `tmp_path/test.db`.

**Do not "fix" this to `:memory:`** — it cannot work here, for two reasons:
- `":memory:"` is **per-connection**. `SQLiteDataStore(db_path)` calls `init_db(db_path)` and then `get_connection(db_path)`, so the schema and the store would land in two *separate* empty databases.
- **WAL is unavailable in memory.** `PRAGMA journal_mode=WAL` on `:memory:` silently returns `memory`, so the tests would stop exercising the journal mode this codebase depends on for concurrent orchestrator/worker writes.

`tmp_path` is already per-test, so the fixture is fresh either way.

## Common Gotchas

- **`birthScale` in the viz**: entities get a `birthScale` CSS property for their entrance animation. If you add new entity fields, make sure the viz ignores unknown properties gracefully.
- **CORS in viz iframe**: the `cosmic-viz.html` fetches the graph endpoint directly. If the orchestrator URL changes, update the meta tag / env var that the viz reads.
- **Bedrock model IDs**: always include the `us.` prefix and the `-v1:0` suffix. The exact string matters — Bedrock rejects anything that doesn't match a registered inference profile.
- **WAL mode required**: if you add a new SQLite connection anywhere, add the PRAGMA statements. Forgetting causes `database is locked` errors under load.
- **Domain path format**: paths use `/` as separator (e.g., `techniques/wet-blending`). Treat as a hierarchical key, not a filesystem path. The `LIKE ? || '%'` pattern in queries does prefix matching.
- **`job_id` on entity_sources**: the `entity_sources` table has a `job_id` column added after initial design. The `/entities?job_id=` filter scopes the entity list to entities extracted by a specific job — useful for the extraction detail page.
- **SIGILL (exit 132) on Apple Silicon**: on a Mac under Docker Desktop / Colima, importing `cryptography` / `pypdf` / `simmer-sdk` can crash a container with SIGILL — the VM advertises ARM crypto features (SME/SVE2) it can't execute, so OpenSSL faults. Fix is `OPENSSL_armcap=0` (set in `docker-compose.ollama.yml` for the Mac-local stack; NOT on real Linux like the Spark, which keeps hardware crypto). Full writeup + when-to-use table: `docs/troubleshooting-local-dev.md`.
