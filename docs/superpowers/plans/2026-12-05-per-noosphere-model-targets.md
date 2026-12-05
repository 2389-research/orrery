# Per-noosphere model targets Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let each noosphere choose where its summaries, classification and extraction run: `local`,
`remote`, or a named target such as `aibox2`. A noosphere with no setting keeps today's behaviour.

**Architecture:**
- A pure, mirrored module (`model_targets.py`) parses named targets from the environment and turns
  a noosphere's registry entry into a `(target, model)` choice per role.
- A small router builds and caches one `Relay` per named target.
- Thin per-process wrappers find the registry entry: the worker from the workspace DB path, the
  orchestrator from the request's workspace id. The ingestion call sites ask the wrapper instead
  of using the main relay and global model.

**Tech Stack:** Python 3.12, FastAPI (orchestrator), worker job modules, `orrery_relay.Relay`, pytest.

**Spec:** `docs/superpowers/specs/2026-12-05-per-noosphere-model-targets-design.md`

## Global Constraints

- **Roles are exactly** `summarization`, `classification`, `extraction`.
- **Built-in targets:**
  - `local`: the main relay and global models, today's behaviour.
  - `remote`: the relay from `build_summarization_relay(settings)`, i.e. `SUMMARIZATION_*`.
- **Named targets:** `MODEL_TARGETS=<comma-separated names>`. For each name `N`, the env keys are
  `MODEL_TARGET_<N>_BACKEND`, `_GATEWAY_URL`, `_API_KEY`, `_MODEL`, and optionally
  `_REASONING_EFFORT`, `_TIMEOUT_SECONDS`, `_CONCURRENCY`.
  - `<N>` is the name upper-cased with `-` mapped to `_`.
  - Names are matched case-insensitively and stored lower-case.
  - `local` and `remote` are reserved names.
- **Registry fields (no secrets):** `model_target`; `summarization_target`, `summarization_model`;
  `classification_target`, `classification_model`; `extraction_target`, `extraction_model`.
- **Precedence per role:**
  - **target:** the role field, then `model_target`, then `local`;
  - **model:** the role model, then the target's `_MODEL`, then `settings.summarization_model`,
    `settings.classification_model` or `settings.extraction_model`.
- **Fallback:** an unknown or unbuildable target means `local` plus a `logger.warning` naming the
  workspace and target. Never raise or drop work.
- **Mirroring:** `orchestrator/src/pipeline/model_targets.py` is byte-identical to
  `worker/src/model_targets.py` below the ABOUTME header, checked in
  `orchestrator/tests/test_schema_mirror.py`. The module imports stdlib and `orrery_relay` only.
- **Unchanged:** `PUT /workspaces/{id}/summarization`, `resolve_summarization(...)` and their
  tests keep their current behaviour.
- **Out of scope:** simmer, judge, evaluate_spec, normalization judge, search expansion,
  commentary. `_CONCURRENCY` is parsed and stored but not used yet.
- **Running tests:**
  - worker: in the worker image, `docker run --rm -e OPENSSL_armcap=0 -v "$PWD/worker/src:/app/worker/src" -v "$PWD/worker/tests:/app/worker/tests" -v "$PWD/scripts:/app/scripts" -w /app/worker --entrypoint sh ghcr.io/2389-research/orrery-worker:latest -c 'uv pip install -q --python .venv/bin/python pytest pytest-asyncio >/dev/null 2>&1; .venv/bin/python -m pytest -q -p no:cacheprovider <tests>'`;
  - orchestrator: natively, `cd orchestrator && AWS_ACCESS_KEY=x AWS_SECRET_KEY=y AWS_REGION=us-east-1 .venv/bin/python -m pytest -q <tests>`.
  - Known: 7 pre-existing failures in `test_summarization_model_routing.py` on main.
- **PR #144:** if `feat/tubes-source` (PR #144) is merged before Task 3 runs, Task 3 also covers
  `worker/src/jobs/sync_tubes.py`, which passes `relay` and `settings.classification_model` into
  `_process_session`.

## Review Focus

1. **A typo'd target in the registry** (`"aibx2"`): that role runs locally, and a warning names the
   workspace and target. Test in Task 1.
2. **A named target with missing config** (`MODEL_TARGETS=aibox2` but no `_GATEWAY_URL`): the target
   is skipped with one warning at load, and noospheres pointing at it fall back to local. Test in
   Task 1.
3. **A missing or corrupt `registry.json`:** every role resolves to the defaults. Test in Task 1.
4. **`remote` chosen for classification while `SUMMARIZATION_BACKEND` is unset:** local plus a
   warning, not an exception. Test in Task 2.
5. **The API key must never leak:** it doesn't appear in the PUT response or the registry file.
   Test in Task 5.

---

### Task 1: Mirrored core module

**Files:**
- Create: `worker/src/model_targets.py`
- Create: `orchestrator/src/pipeline/model_targets.py`, byte-identical below the ABOUTME lines
- Test: `worker/tests/test_model_targets.py`
- Modify: `orchestrator/tests/test_schema_mirror.py` (add `test_model_targets_is_mirrored`, same
  shape as `test_silo_is_mirrored`)

**Interfaces:**
- Produces:
  - `ROLES: tuple[str, ...] = ("summarization", "classification", "extraction")`
  - `@dataclass(frozen=True) TargetConfig(name: str, backend: str, gateway_url: str, api_key: str, model: str, reasoning_effort: str = "", timeout_seconds: float = 0.0, concurrency: int = 0)`
  - `load_targets(env: Mapping[str, str]) -> dict[str, TargetConfig]`
  - `registry_entry(registry_path: str, workspace_id: str) -> dict | None`
  - `choose(entry: dict | None, role: str) -> tuple[str, str | None]`, returning (target name, explicit model or None)
  - `class ModelRouter(settings, *, local_relay, summ_relay=None, targets: dict[str, TargetConfig] | None = None)` with `resolve(role: str, entry: dict | None, workspace: str = "") -> tuple[Relay, str]`

- [ ] **Step 1: Write the failing tests** in `worker/tests/test_model_targets.py`:
  - `test_load_targets_parses_named_target`: env `{"MODEL_TARGETS": "aibox2", "MODEL_TARGET_AIBOX2_BACKEND": "openai", "MODEL_TARGET_AIBOX2_GATEWAY_URL": "http://aibox02:8000/v1", "MODEL_TARGET_AIBOX2_API_KEY": "k", "MODEL_TARGET_AIBOX2_MODEL": "gemma4:26b", "MODEL_TARGET_AIBOX2_CONCURRENCY": "16"}` gives `targets["aibox2"].model == "gemma4:26b"` and `.concurrency == 16`.
  - `test_target_missing_url_is_skipped_with_warning` (Review Focus 2): no `_GATEWAY_URL` means `"aibox2" not in targets` and `caplog` has a warning containing `aibox2`.
  - `test_reserved_names_rejected`: `MODEL_TARGETS="local,remote"` gives `{}`.
  - `test_choose_precedence`:
    - `choose(None, "extraction") == ("local", None)`
    - `choose({"model_target": "aibox2"}, "classification") == ("aibox2", None)`
    - `choose({"model_target": "aibox2", "summarization_target": "remote", "summarization_model": "deepseek-4.1-flash"}, "summarization") == ("remote", "deepseek-4.1-flash")`
    - `choose({"summarization_target": "remote"}, "classification") == ("local", None)`
  - `test_registry_entry_missing_or_corrupt` (Review Focus 3): a missing path, a non-JSON file and a JSON dict (not a list) all give `None`.
  - `test_router_defaults_preserve_today`: `targets={}` and no entry give `(local_relay, settings.<role>_model)` for every role.
  - `test_router_named_target_builds_once`: `ModelRouter(settings, local_relay=L, targets=load_targets(env))` resolving `"aibox2"` twice returns the same `Relay` object, whose `backend` is `"openai"`, with model `"gemma4:26b"`.
  - `test_router_unknown_target_falls_back` (Review Focus 1): entry `{"model_target": "aibx2"}` gives `(L, settings.extraction_model)` and a warning containing both `aibx2` and the workspace string.
  - `test_router_unbuildable_target_falls_back`: a target whose `backend="nope"` makes Relay construction raise. Result: local plus a warning, and the failure is cached, so the second resolve logs nothing new.

- [ ] **Step 2: Run them to verify they fail.** Expected: `ModuleNotFoundError: src.model_targets`.

- [ ] **Step 3: Implement `worker/src/model_targets.py`.**
  - `Relay` for a named target is built as `Relay(backend=t.backend, gateway_url=t.gateway_url, gateway_api_key=t.api_key, ollama_url=settings.ollama_url, reasoning_effort=t.reasoning_effort or None, timeout=t.timeout_seconds or None, ollama_num_ctx=settings.ollama_num_ctx, ollama_keep_alive=settings.ollama_keep_alive)`, matching `build_summarization_relay`.
  - The router caches built relays per name, failures included as `None`.
  - Role model fallback is `getattr(settings, f"{role}_model")`.
  - `remote` uses `summ_relay`, or local with a warning if it's `None`.
  - Copy the file to `orchestrator/src/pipeline/model_targets.py` with an orchestrator ABOUTME header.

- [ ] **Step 4: Run the worker tests and the orchestrator mirror test.** Expected: PASS, including `test_model_targets_is_mirrored`.

- [ ] **Step 5: Commit** with `feat(models): named model targets + per-noosphere choice (mirrored core)`.

### Task 2: Worker resolver; summarization through it

**Files:**
- Create: `worker/src/model_route.py`
- Modify: `worker/src/summarization_route.py`. `resolve_summarization` becomes a wrapper over
  `resolve_model("summarization", ...)`. Keep `workspace_summarization_config` as is for its tests.
- Test: `worker/tests/test_model_route.py`. The existing `worker/tests/test_summarization_route.py`
  must stay green.

**Interfaces:**
- Consumes: Task 1's `load_targets`, `registry_entry`, `ModelRouter`.
- Produces:
  - `resolve_model(role: str, settings, db_path: str, *, local_relay, summ_relay=None, env=None) -> tuple[Relay, str]`
  - `db_path_of(conn) -> str`, the main DB path from `PRAGMA database_list`, for callers that only hold a connection.

- [ ] **Step 1: Write the failing tests:**
  - `test_resolve_model_reads_registry_by_workspace_dir`: `tmp_path/workspaces/registry.json` has `[{"id": "ws1", "model_target": "aibox2"}]`; `settings.db_path=str(tmp_path/"orrery.db")`; `db_path=str(tmp_path/"workspaces"/"ws1"/"orrery.db")`; the env defines `aibox2`. Resolving `classification` returns a relay with `backend == "openai"` and model `gemma4:26b`.
  - `test_remote_for_classification_without_summarization_backend` (Review Focus 4): entry `{"classification_target": "remote"}` with `summ_relay=None` gives `(local_relay, settings.classification_model)` and a warning.
  - `test_clover_like_entry_unchanged`: `{"summarization_target": "remote", "summarization_model": "deepseek-4.1-flash"}` routes summarization to `(summ_relay, "deepseek-4.1-flash")`, while classification and extraction go to `(local_relay, global model)`.
  - `test_db_path_of`: on a `get_connection(test_db)` connection it returns `test_db`.
- [ ] **Step 2: Run them to verify they fail.**
- [ ] **Step 3: Implement.** The registry path is `os.path.join(os.path.dirname(settings.db_path), "workspaces", "registry.json")` and the workspace id is `Path(db_path).parent.name`, the same as `workspace_summarization_config`. Targets come from `load_targets(env or os.environ)`.
- [ ] **Step 4: Run `test_model_route.py`, `test_summarization_route.py` and `test_model_targets.py`.** Expected: PASS.
- [ ] **Step 5: Commit** with `feat(worker): resolve_model per workspace; summarization routes through it`.

### Task 3: Worker classification call sites

**Files (modify):**
- `worker/src/jobs/ingest_meridian.py`, the 2 `classify_document` calls;
- `ingest_ccvault.py`, `ingest_repo.py`, `ingest_tracker_runs.py`;
- `ingest_pdf.py`, both `classify_document` and the `describe_page` model;
- `sync_repo.py` (it already derives `db_path` from the connection; use `db_path_of`);
- `upsert_document.py` `_classify_and_assign` (no db_path; use `db_path_of(conn)`);
- `sync_tubes.py`, if #144 is merged.

**Interfaces:** Consumes `resolve_model("classification", settings, db_path, local_relay=relay, summ_relay=build_summarization_relay(settings))`. Each site uses the returned `(relay, model)` in place of `relay` and `settings.classification_model`.

- [ ] **Step 1: Write the failing test** `worker/tests/test_model_route_call_sites.py::test_ingest_meridian_classifies_on_the_workspace_target`. Use the existing `tests/test_ingest_meridian.py::_setup` fake fetch and relay. Monkeypatch `src.jobs.ingest_meridian.resolve_model` to record the `role` argument and return a sentinel relay. Assert that `classify_document` received the sentinel relay and `"classification"` was requested. Add a parallel test for `upsert_document._classify_and_assign`.
- [ ] **Step 2: Run it to verify it fails.**
- [ ] **Step 3: Change each listed site.** Build `summ_relay` once per job where the job already builds one.
- [ ] **Step 4: Run** `test_model_route_call_sites.py`, `test_ingest_meridian*.py`, `test_ingest_ccvault*.py`, `test_sync_repo*.py`, `test_upsert_document*.py` and `test_ingest_pdf*.py` (whichever exist). Expected: PASS.
- [ ] **Step 5: Commit** with `feat(worker): classification follows the noosphere's model target`.

### Task 4: Worker extraction call sites

**Files (modify):**
- `worker/src/jobs/upsert_document.py`: `extract_document_entities(...)` gains `model: str | None = None`, defaulting to `settings.extraction_model`, and `upsert_document` resolves extraction for its workspace;
- `worker/src/jobs/extract_batch.py`: resolve once per job, and pass `relay` and `model` into `extract_document_entities`;
- `worker/src/jobs/extract_batch_image.py`: the same, for its `model=settings.extraction_model` call.

**Interfaces:** Consumes `resolve_model("extraction", ...)`. Produces `extract_document_entities(conn, relay, settings, *, doc_id, chunks, spec, model=None, ...)`.

- [ ] **Step 1: Write the failing test** `test_extract_batch_uses_the_workspace_extraction_target`. Monkeypatch `resolve_model` in `src.jobs.extract_batch` to return `(fake_relay, "gemma4:26b")`. Assert that `fake_relay.complete` was called with `model="gemma4:26b"`. Also add `test_extract_document_entities_defaults_to_global_model`, with no `model` given.
- [ ] **Step 2: Run it to verify it fails.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the new tests plus `test_extract_batch*.py` and `test_upsert_document*.py`. Expected: PASS.
- [ ] **Step 5: Commit** with `feat(worker): extraction follows the noosphere's model target`.

### Task 5: Orchestrator: upload and reclassify routes, plus `PUT /workspaces/{id}/models`

**Files:**
- Create: `orchestrator/src/pipeline/model_route.py` with `resolve_model_for_workspace(role: str, settings, workspace_id: str | None, *, local_relay) -> tuple[Relay, str]`. It reads the registry via `workspace_routes._registry_path(create=False)` and builds `summ_relay` like the worker's `build_summarization_relay`. If there is no workspace id, it resolves the defaults.
- Modify: `orchestrator/src/routes/ingest.py`. The `classify_document` call at about line 104 and the `extract_document` calls at about lines 121, 154 and 286 use the resolved relay and model for `auth.user.workspace_id`.
- Modify: `orchestrator/src/routes/reclassify.py`, its `classify_document` call.
- Modify: `orchestrator/src/models.py`. Add `RoleModel(BaseModel): target: str; model: str | None = None` and `SetModelsRequest(BaseModel): model_target: str | None = None; summarization: RoleModel | None = None; classification: RoleModel | None = None; extraction: RoleModel | None = None`.
- Modify: `orchestrator/src/routes/workspace_routes.py`. Add `PUT /workspaces/{workspace_id}/models`, admin plus `require_writable` like the summarization route.
  - **Validation:** each named target must be in `{"local", "remote"} | set(load_targets(os.environ))`; otherwise return 400 listing the allowed names.
  - **Writes:** the given fields. A `model` of `None` clears that role's model, and `model_target: ""` clears the shorthand.
  - **Returns** the six role fields plus `model_target`, and nothing from env.
  - **Unknown workspace:** 404.
- Test: `orchestrator/tests/test_workspace_models.py`.

**Interfaces:** Consumes Task 1's `ModelRouter`, `load_targets`, `registry_entry` and `choose` (mirror).

- [ ] **Step 1: Write the failing tests:**
  - `test_put_models_sets_shorthand_and_reads_back`
  - `test_put_models_rejects_unconfigured_target`: 400, and the body lists `local` and `remote`.
  - `test_put_models_never_returns_or_stores_secrets` (Review Focus 5): with `MODEL_TARGET_AIBOX2_API_KEY=sekrit` set, `"sekrit"` appears in neither the response JSON nor the registry file.
  - `test_summarization_endpoint_unchanged`: the existing behaviour.
  - `test_upload_classifies_on_workspace_target`: monkeypatch `resolve_model_for_workspace` in `routes.ingest` to record the roles requested, and assert both `"classification"` and `"extraction"` were requested for the header's workspace.
- [ ] **Step 2: Run them to verify they fail.**
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `test_workspace_models.py`, `test_summarization_route.py`, `test_schema_mirror.py`, the ingest route tests, then the full orchestrator suite. Expected: PASS.
- [ ] **Step 5: Commit** with `feat(orchestrator): per-workspace model targets on upload/reclassify + PUT /workspaces/{id}/models`.

### Task 6: Docs and config

**Files:**
- Modify: `.env.example`. Add a commented `MODEL_TARGETS=aibox2` block with the `MODEL_TARGET_AIBOX2_*` keys, their meaning, and a placeholder key.
- Modify: `CLAUDE.md`. Under "Model Names" / the summarization notes, add a short "Per-noosphere model targets" subsection covering:
  - the three roles, the targets, and the precedence;
  - that it is set with `PUT /workspaces/{id}/models`;
  - the fallback;
  - what is out of scope.
- Modify: the spec's "Rollout on the Spark" if anything changed during implementation.

- [ ] **Step 1: Write the docs.** No test.
- [ ] **Step 2: Run the full worker and orchestrator suites** one last time. Expected: only the 7 known `test_summarization_model_routing` failures.
- [ ] **Step 3: Commit** with `docs: per-noosphere model targets`.
