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
