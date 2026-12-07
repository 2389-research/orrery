# ABOUTME: Tests for the worker's resolve_model: registry lookup by workspace DB path, the
# ABOUTME: Clover-style remote summarization staying as-is, and remote-without-relay fallback.

import json
import logging
import os
from unittest import mock

WSID = "ws1"
AIBOX = {
    "MODEL_TARGETS": "aibox2",
    "MODEL_TARGET_AIBOX2_BACKEND": "openai",
    "MODEL_TARGET_AIBOX2_GATEWAY_URL": "http://aibox02:8000/v1",
    "MODEL_TARGET_AIBOX2_API_KEY": "k",
    "MODEL_TARGET_AIBOX2_MODEL": "gemma4:26b",
}
LOCAL, REMOTE = object(), object()


def _setup(tmp_path, entry):
    ws_dir = tmp_path / "workspaces"
    (ws_dir / WSID).mkdir(parents=True)
    (ws_dir / "registry.json").write_text(json.dumps([entry]))
    env = {"DB_PATH": str(tmp_path / "orrery.db"), "SUMMARIZATION_MODEL": "sum-global",
           "CLASSIFICATION_MODEL": "cls-global", "EXTRACTION_MODEL": "ext-global"}
    with mock.patch.dict(os.environ, env, clear=True):
        from src.config import get_settings
        return get_settings(), str(ws_dir / WSID / "orrery.db")


def test_resolve_model_reads_registry_by_workspace_dir(tmp_path):
    from src.model_route import resolve_model
    s, db = _setup(tmp_path, {"id": WSID, "model_target": "aibox2"})
    relay, model = resolve_model("classification", s, db, local_relay=LOCAL, env=AIBOX)
    assert relay is not LOCAL and relay._backend == "openai"
    assert model == "gemma4:26b"


def test_remote_for_classification_without_summarization_backend(tmp_path, caplog):
    from src.model_route import resolve_model
    s, db = _setup(tmp_path, {"id": WSID, "classification_target": "remote"})
    with caplog.at_level(logging.WARNING):
        out = resolve_model("classification", s, db, local_relay=LOCAL, summ_relay=None, env={})
    assert out == (LOCAL, "cls-global")
    assert "remote" in caplog.text


def test_clover_like_entry_unchanged(tmp_path):
    from src.model_route import resolve_model
    s, db = _setup(tmp_path, {"id": WSID, "summarization_target": "remote",
                              "summarization_model": "deepseek-4.1-flash"})
    assert resolve_model("summarization", s, db, local_relay=LOCAL, summ_relay=REMOTE, env={}) == \
        (REMOTE, "deepseek-4.1-flash")
    assert resolve_model("classification", s, db, local_relay=LOCAL, summ_relay=REMOTE, env={}) == \
        (LOCAL, "cls-global")
    assert resolve_model("extraction", s, db, local_relay=LOCAL, summ_relay=REMOTE, env={}) == \
        (LOCAL, "ext-global")


def test_summarization_wrapper_follows_model_target(tmp_path):
    """The old summarization resolver now sees the shorthand too."""
    from src.summarization_route import resolve_summarization
    s, db = _setup(tmp_path, {"id": WSID, "model_target": "aibox2"})
    with mock.patch.dict(os.environ, AIBOX):
        relay, model = resolve_summarization(s, db, local_relay=LOCAL, summ_relay=REMOTE)
    assert relay._backend == "openai" and model == "gemma4:26b"


def test_db_path_of(test_db):
    from src.db import get_connection
    from src.model_route import db_path_of
    conn = get_connection(test_db)
    try:
        assert os.path.realpath(db_path_of(conn)) == os.path.realpath(test_db)
    finally:
        conn.close()


def test_named_target_relay_built_once_across_calls(tmp_path, monkeypatch):
    """Final review I1: each resolve_model call used to build a fresh router, so a named
    target's Relay was rebuilt per document and its warnings repeated per document."""
    import src.model_targets as mt
    from src.model_route import resolve_model
    mt.reset_caches()
    built = []
    real_relay = mt.Relay

    def counting_relay(*a, **k):
        built.append(k.get("backend"))
        return real_relay(*a, **k)
    monkeypatch.setattr(mt, "Relay", counting_relay)
    s, db = _setup(tmp_path, {"id": WSID, "model_target": "aibox2"})
    a = resolve_model("classification", s, db, local_relay=LOCAL, env=AIBOX)
    b = resolve_model("extraction", s, db, local_relay=LOCAL, env=AIBOX)
    assert a[0] is b[0] and built == ["openai"]


def test_missing_config_warns_once_across_calls(tmp_path, caplog):
    import src.model_targets as mt
    from src.model_route import resolve_model
    mt.reset_caches()
    env = {k: v for k, v in AIBOX.items() if k != "MODEL_TARGET_AIBOX2_GATEWAY_URL"}
    s, db = _setup(tmp_path, {"id": WSID, "model_target": "aibox2"})
    with caplog.at_level(logging.WARNING):
        for _ in range(5):
            resolve_model("extraction", s, db, local_relay=LOCAL, env=env)
    assert caplog.text.count("missing GATEWAY_URL") == 1
