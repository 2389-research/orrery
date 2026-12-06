# ABOUTME: Ingestion call sites ask resolve_model for the workspace's target: classification
# ABOUTME: (session ingest, upsert_document) and extraction (extract_batch, upsert_document).

import asyncio

import src.jobs.ingest_meridian as meridian
import src.jobs.upsert_document as upsert
from src.db import get_connection
from tests.test_ingest_meridian import MAIN, RECS, SUB, _fake_fetch, _setup

SENTINEL = object()


def test_ingest_meridian_classifies_on_the_workspace_target(monkeypatch, test_db):
    cid, job = _setup(monkeypatch, test_db, _fake_fetch([MAIN, SUB], RECS))
    roles, seen = [], []

    def fake_resolve(role, settings, db_path, *, local_relay, summ_relay=None, env=None):
        roles.append(role)
        return SENTINEL, "cls-on-target"
    monkeypatch.setattr(meridian, "resolve_model", fake_resolve)

    async def recording_classify(relay, title, excerpt, existing_taxonomy, model):
        seen.append((relay, model))
        return {"primary_domain": "software/auth", "secondary_domains": []}
    monkeypatch.setattr(meridian, "classify_document", recording_classify)

    asyncio.run(meridian.run_ingest_meridian(job, test_db))
    assert "classification" in roles
    assert seen and all(r is SENTINEL and m == "cls-on-target" for r, m in seen)


def test_upsert_classify_uses_the_workspace_target(monkeypatch, test_db):
    roles, seen = [], []

    def fake_resolve(role, settings, db_path, *, local_relay, summ_relay=None, env=None):
        roles.append((role, db_path))
        return SENTINEL, "cls-on-target"
    monkeypatch.setattr(upsert, "resolve_model", fake_resolve)

    async def recording_classify(relay, title, excerpt, existing_taxonomy, model):
        seen.append((relay, model))
        return {"primary_domain": None, "secondary_domains": []}
    monkeypatch.setattr(upsert, "classify_document", recording_classify)

    from src.config import get_settings
    conn = get_connection(test_db)
    try:
        asyncio.run(upsert._classify_and_assign(conn, object(), get_settings(), "d1", "t", "body"))
    finally:
        conn.close()
    assert roles and roles[0][0] == "classification"
    assert seen == [(SENTINEL, "cls-on-target")]


# ── extraction ───────────────────────────────────────────────────────────────────────────

import json
from types import SimpleNamespace

import src.jobs.extract_batch as extract_batch
from tests.test_extract_batch_scope import _run, _seed


class _RecordingRelay:
    def __init__(self):
        self.models = []

    async def complete(self, model, max_tokens, messages, **kw):
        self.models.append(model)
        return SimpleNamespace(text=json.dumps({"entities": [{"name": "alpha", "type": "Thing"}]}))


async def test_extract_batch_uses_the_workspace_extraction_target(tmp_path, monkeypatch):
    db_path = str(tmp_path / "test.db")
    spec_id, _ = _seed(db_path, content_type="code_intent", n=1)
    rec, roles = _RecordingRelay(), []

    def fake_resolve(role, settings, db_path, *, local_relay, summ_relay=None, env=None):
        roles.append(role)
        return rec, "gemma4:26b"
    monkeypatch.setattr(extract_batch, "resolve_model", fake_resolve)
    await _run(db_path, spec_id, "code_intent", monkeypatch)
    assert "extraction" in roles
    assert rec.models and set(rec.models) == {"gemma4:26b"}


async def test_extract_document_entities_defaults_to_global_model(tmp_path):
    from src.config import get_settings
    db_path = str(tmp_path / "test.db")
    _, doc_ids = _seed(db_path, content_type="code_intent", n=1)
    conn = get_connection(db_path)
    try:
        chunk = conn.execute("SELECT id, text FROM chunks WHERE document_id=?", (doc_ids[0],)).fetchone()
        kw = dict(doc_id=doc_ids[0], chunks=[(chunk[0], chunk[1])], spec="Extract.", spec_version=1,
                  scope="general", job_id=None, doc_path="p", collection_name=None)
        rec = _RecordingRelay()
        await upsert.extract_document_entities(conn, rec, get_settings(), **kw)
        await upsert.extract_document_entities(conn, rec, get_settings(), model="m2", **kw)
    finally:
        conn.close()
    assert rec.models == [get_settings().extraction_model, "m2"]


def test_process_session_requires_classify_relay():
    """Final review I2: callers must say where classification runs. A caller that omits it
    (e.g. an older sync_tubes on rebase) fails loudly instead of quietly classifying locally."""
    import inspect
    import pytest
    sig = inspect.signature(meridian._process_session)
    p = sig.parameters["classify_relay"]
    assert p.kind is inspect.Parameter.KEYWORD_ONLY and p.default is inspect.Parameter.empty
    with pytest.raises(TypeError):
        asyncio.run(meridian._process_session(None, None, "m", "c", [], None, "cid", {"session_key": "k"}))


def test_sync_tubes_classifies_on_the_workspace_target(monkeypatch, test_db, tmp_path):
    """Agent-tubes sessions (the motivating aibox2 noosphere) classify on the workspace's target."""
    import src.jobs.sync_tubes as tubes
    from tests.test_tubes_source import _Lake, _bundle, _claude, _frame
    from tests.test_tubes_source import _setup as tubes_setup
    lake = _Lake()
    lake.add("b1", "claude", _bundle(
        _frame("sA", 0, _claude("u1", "user", "build the parser", "2026-12-01T10:00:00Z")),
        _frame("sA", 1, _claude("u2", "assistant", [{"type": "text", "text": "x" * 5000}], "2026-12-01T10:01:00Z")),
    ), first_ts=1)
    cid, job = tubes_setup(monkeypatch, test_db, lake, tmp_path)
    roles, seen = [], []

    def fake_resolve(role, settings, db_path, *, local_relay, summ_relay=None, env=None):
        roles.append(role)
        return SENTINEL, "cls-on-target"
    monkeypatch.setattr(tubes, "resolve_model", fake_resolve)

    async def recording_classify(relay, title, excerpt, existing_taxonomy, model):
        seen.append((relay, model))
        return {"primary_domain": "software/agents", "secondary_domains": []}
    monkeypatch.setattr(meridian, "classify_document", recording_classify)
    asyncio.run(tubes.run_sync_tubes(job(), test_db))
    assert "classification" in roles
    assert seen == [(SENTINEL, "cls-on-target")]
