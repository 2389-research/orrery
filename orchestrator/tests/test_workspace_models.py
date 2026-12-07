# ABOUTME: PUT /workspaces/{id}/models (per-noosphere model targets) and the upload route
# ABOUTME: classifying + extracting on the workspace's target; secrets never reach registry/response.

import os

import pytest

import src.routes.ingest as ingest_mod
from src.routes import workspace_routes
from src.routes.workspace_routes import _load_registry

AIBOX = {
    "MODEL_TARGETS": "aibox2",
    "MODEL_TARGET_AIBOX2_BACKEND": "openai",
    "MODEL_TARGET_AIBOX2_GATEWAY_URL": "http://aibox02:8000/v1",
    "MODEL_TARGET_AIBOX2_API_KEY": "sekrit",
    "MODEL_TARGET_AIBOX2_MODEL": "gemma4:26b",
}


@pytest.fixture
def aibox_env(monkeypatch):
    for k, v in AIBOX.items():
        monkeypatch.setenv(k, v)


def _entry(wid="default"):
    return next(w for w in _load_registry() if w["id"] == wid)


def test_put_models_sets_shorthand_and_reads_back(test_client, aibox_env):
    r = test_client.put("/workspaces/default/models", json={"model_target": "aibox2"})
    assert r.status_code == 200, r.text
    assert r.json()["model_target"] == "aibox2"
    assert _entry()["model_target"] == "aibox2"


def test_put_models_role_override_and_clear(test_client):
    r = test_client.put("/workspaces/default/models",
                        json={"extraction": {"target": "local", "model": "gemma4:e4b"}})
    assert r.status_code == 200
    assert _entry()["extraction_target"] == "local" and _entry()["extraction_model"] == "gemma4:e4b"
    test_client.put("/workspaces/default/models", json={"extraction": {"target": "local", "model": None}})
    assert "extraction_model" not in _entry()
    test_client.put("/workspaces/default/models", json={"model_target": "local"})
    test_client.put("/workspaces/default/models", json={"model_target": ""})
    assert "model_target" not in _entry()


def test_put_models_rejects_unconfigured_target(test_client, monkeypatch):
    monkeypatch.delenv("MODEL_TARGETS", raising=False)
    r = test_client.put("/workspaces/default/models", json={"model_target": "aibox2"})
    assert r.status_code == 400
    assert "local" in r.text and "remote" in r.text
    assert "model_target" not in _entry()


def test_put_models_never_returns_or_stores_secrets(test_client, aibox_env):
    r = test_client.put("/workspaces/default/models",
                        json={"model_target": "aibox2", "classification": {"target": "aibox2"}})
    assert r.status_code == 200
    assert "sekrit" not in r.text
    # Through the module attribute: conftest sandboxes the registry by patching it, and a
    # name imported at load time would read the developer's real registry instead.
    with open(workspace_routes._registry_path(create=False)) as fh:
        body = fh.read()
    assert "aibox2" in body          # it really is the registry this test just wrote
    assert "sekrit" not in body


def test_put_models_unknown_workspace_404(test_client):
    assert test_client.put("/workspaces/nope/models", json={"model_target": "local"}).status_code == 404


def test_upload_classifies_and_extracts_on_workspace_target(test_client, monkeypatch):
    roles, used = [], []
    sentinel = object()

    def fake_resolve(role, settings, workspace_id, *, local_relay):
        roles.append((role, workspace_id))
        return sentinel, f"{role}-model"
    monkeypatch.setattr(ingest_mod, "resolve_model_for_workspace", fake_resolve)

    async def fake_classify(relay, title, excerpt, existing_taxonomy, model):
        used.append(("classify", relay, model))
        return {"primary_domain": "software/testing", "secondary_domains": []}

    async def fake_extract(relay, chunks, spec, model, **kw):
        used.append(("extract", relay, model))
        return []
    monkeypatch.setattr(ingest_mod, "classify_document", fake_classify)
    monkeypatch.setattr(ingest_mod, "extract_document", fake_extract)

    r = test_client.post("/ingest/text", json={"title": "t", "content": "some text to ingest"})
    assert r.status_code == 201, r.text
    assert {role for role, _ in roles} == {"classification", "extraction"}
    assert ("classify", sentinel, "classification-model") in used
    assert ("extract", sentinel, "extraction-model") in used


def test_remote_for_classification_or_extraction_needs_a_model(test_client):
    """Final review: `remote` has no default model for these roles, so the global local model
    names would be sent to the remote relay and every job would fail."""
    r = test_client.put("/workspaces/default/models", json={"model_target": "remote"})
    assert r.status_code == 400 and "model" in r.text
    r = test_client.put("/workspaces/default/models", json={"extraction": {"target": "remote"}})
    assert r.status_code == 400
    r = test_client.put("/workspaces/default/models",
                        json={"extraction": {"target": "remote", "model": "deepseek-4.1-flash"}})
    assert r.status_code == 200
    r = test_client.put("/workspaces/default/models", json={"summarization": {"target": "remote"}})
    assert r.status_code == 200          # summaries keep the old meaning (global summarization model)


def test_role_target_can_be_cleared_to_inherit(test_client, aibox_env):
    test_client.put("/workspaces/default/models",
                    json={"classification": {"target": "local", "model": "x"}})
    r = test_client.put("/workspaces/default/models", json={"classification": {"target": ""}})
    assert r.status_code == 200
    assert "classification_target" not in _entry() and "classification_model" not in _entry()


def test_whitespace_is_trimmed(test_client, aibox_env):
    r = test_client.put("/workspaces/default/models",
                        json={"model_target": "  ", "extraction": {"target": " aibox2 ", "model": "  gemma4:26b "}})
    assert r.status_code == 200
    e = _entry()
    assert "model_target" not in e
    assert e["extraction_target"] == "aibox2" and e["extraction_model"] == "gemma4:26b"


def test_orchestrator_honours_remote_like_the_worker(test_client, monkeypatch):
    """PR #145 review: uploads must classify on `remote` (SUMMARIZATION_*) like worker ingest,
    not silently run locally, or one noosphere's docs get different models per door."""
    from src.config import get_settings
    from src.pipeline import model_targets
    from src.pipeline.model_route import resolve_model_for_workspace
    model_targets.reset_caches()
    monkeypatch.setenv("SUMMARIZATION_BACKEND", "openai")
    monkeypatch.setenv("SUMMARIZATION_GATEWAY_URL", "https://gw.example/v1")
    monkeypatch.setenv("SUMMARIZATION_GATEWAY_API_KEY", "k")
    r = test_client.put("/workspaces/default/models",
                        json={"classification": {"target": "remote", "model": "deepseek-4.1-flash"}})
    assert r.status_code == 200
    local = object()
    relay, model = resolve_model_for_workspace("classification", get_settings(), "default", local_relay=local)
    assert relay is not local and relay._backend == "openai" and model == "deepseek-4.1-flash"
    model_targets.reset_caches()


def test_directory_ingest_keeps_its_workspace_mid_run(test_client, monkeypatch, tmp_path):
    """CodeRabbit on #145: in local mode auth.user is a shared object another request's
    X-Workspace-Id can change mid-run; a directory ingest must route every file by the
    workspace it started in."""
    from src.auth import DEV_USER
    monkeypatch.setattr(DEV_USER, "workspace_id", DEV_USER.workspace_id)   # restored after the test
    (tmp_path / "a.md").write_text("first file")
    (tmp_path / "b.md").write_text("second file")
    seen = []

    def fake_resolve(role, settings, workspace_id, *, local_relay):
        seen.append(workspace_id)
        return object(), "m"
    monkeypatch.setattr(ingest_mod, "resolve_model_for_workspace", fake_resolve)

    async def fake_classify(relay, title, excerpt, existing_taxonomy, model):
        from src.auth import DEV_USER
        DEV_USER.workspace_id = "someone-else"       # another request lands mid-run
        return {"primary_domain": "software/testing", "secondary_domains": []}

    async def fake_extract(relay, chunks, spec, model, **kw):
        return []
    monkeypatch.setattr(ingest_mod, "classify_document", fake_classify)
    monkeypatch.setattr(ingest_mod, "extract_document", fake_extract)
    r = test_client.post("/ingest/directory", json={"path": str(tmp_path)})
    assert r.status_code in (200, 201), r.text
    # every file routed by the workspace the run started in, never the other request's
    assert seen and len(set(seen)) == 1 and "someone-else" not in seen


def test_fallback_target_set_read_back_and_cleared(test_client):
    """A noosphere on `remote` (LunaRoute) can fall back to the Spark when it fails."""
    r = test_client.put("/workspaces/default/models", json={
        "summarization": {"target": "local", "model": "gemma4:26b"}, "fallback_target": "local"})
    assert r.status_code == 200 and r.json()["fallback_target"] == "local"
    assert _entry()["fallback_target"] == "local"
    r = test_client.put("/workspaces/default/models", json={"fallback_target": "nope"})
    assert r.status_code == 400
    r = test_client.put("/workspaces/default/models", json={"fallback_target": "local", "fallback_model": " gemma4:e4b "})
    assert _entry()["fallback_model"] == "gemma4:e4b"
    test_client.put("/workspaces/default/models", json={"fallback_target": ""})
    assert "fallback_target" not in _entry() and "fallback_model" not in _entry()


def test_fallback_model_needs_a_fallback_target(test_client):
    r = test_client.put("/workspaces/default/models", json={"fallback_model": "gemma4:e4b"})
    assert r.status_code == 400 and "fallback_target" in r.text
    assert "fallback_model" not in _entry()
