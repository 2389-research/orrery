# ABOUTME: A `tubes` watched source: the scheduled sweep runs a sync_tubes pass over the lake,
# ABOUTME: creating the noosphere's tubes collection + extraction spec once and reusing them.

import json
import uuid

import pytest

import src.jobs.scan_source as scan_source_mod
import src.jobs.sync_tubes_source as tubes_source_mod
from src.db import get_connection, init_db
from src.silo import flow_default_kind


async def _scan(db, source_id="tubes1"):
    job = {"id": str(uuid.uuid4()), "type": "scan_source", "target": source_id,
           "config": json.dumps({"source_id": source_id})}
    await scan_source_mod.run_scan_source(job, db)


def _source(db, config=None, kind="agent_report"):
    init_db(db)
    conn = get_connection(db)
    conn.execute("INSERT INTO watched_sources (id, type, uri, cadence_hours, config_json, provenance_kind) "
                 "VALUES ('tubes1', 'tubes', 'https://tubes.example', 0.25, ?, ?)",
                 (json.dumps(config or {"token_file": "/data/secrets/tubes-token",
                                        "aliases": {"michaelsugimura": "sugi"}}), kind))
    conn.commit()
    conn.close()


@pytest.fixture
def passes(monkeypatch):
    seen = []

    async def fake_run_sync_tubes(job, db_path):
        cfg = json.loads(job["config"])
        seen.append(cfg)
        conn = get_connection(db_path)          # the pass records its result on its own job row
        conn.execute("UPDATE jobs SET result=? WHERE id=?",
                     (json.dumps({"sessions": {"ingested": 2, "updated": 1, "skipped": 0, "retry": 0}}),
                      job["id"]))
        conn.commit()
        conn.close()
    monkeypatch.setattr(tubes_source_mod, "run_sync_tubes", fake_run_sync_tubes)
    return seen


def test_tubes_is_an_agent_report_flow():
    assert flow_default_kind("tubes") == "agent_report"


async def test_first_scan_creates_the_collection_and_spec_and_runs_a_pass(tmp_path, passes):
    db = str(tmp_path / "t.db")
    _source(db)
    await _scan(db)

    assert len(passes) == 1
    cfg = passes[0]
    assert cfg["server"] == "https://tubes.example"
    assert cfg["token_file"] == "/data/secrets/tubes-token"
    assert cfg["aliases"] == {"michaelsugimura": "sugi"}
    conn = get_connection(db)
    col = conn.execute("SELECT id, kind, provenance_kind FROM collections WHERE id=?",
                       (cfg["collection_id"],)).fetchone()
    assert col["kind"] == "tubes" and col["provenance_kind"] == "agent_report"
    spec = conn.execute("SELECT domain_path FROM specs WHERE id=?", (cfg["spec_id"],)).fetchone()
    assert spec is not None and spec["domain_path"] is None      # a general spec, so extraction runs
    stored = json.loads(conn.execute("SELECT config_json FROM watched_sources WHERE id='tubes1'")
                        .fetchone()[0])
    assert stored["collection_id"] == cfg["collection_id"]
    ws = conn.execute("SELECT last_status FROM watched_sources WHERE id='tubes1'").fetchone()
    assert ws["last_status"] == "ok"
    job = conn.execute("SELECT status, result FROM jobs WHERE type='sync_tubes'").fetchone()
    assert job["status"] == "completed" and json.loads(job["result"])["sessions"]["ingested"] == 2
    conn.close()


async def test_later_scans_reuse_the_collection_and_spec(tmp_path, passes):
    db = str(tmp_path / "t.db")
    _source(db)
    await _scan(db)
    await _scan(db)
    assert passes[0]["collection_id"] == passes[1]["collection_id"]
    assert passes[0]["spec_id"] == passes[1]["spec_id"]
    conn = get_connection(db)
    assert conn.execute("SELECT COUNT(*) FROM collections WHERE kind='tubes'").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM specs").fetchone()[0] == 1
    conn.close()


async def test_an_existing_general_spec_is_used(tmp_path, passes):
    db = str(tmp_path / "t.db")
    _source(db)
    conn = get_connection(db)
    conn.execute("INSERT INTO specs (id, domain_path, version, spec_content) VALUES ('g', NULL, 3, 'mine')")
    conn.commit()
    conn.close()
    await _scan(db)
    assert passes[0]["spec_id"] == "g"


async def test_pass_options_in_the_source_config_are_passed_through(tmp_path, passes):
    db = str(tmp_path / "t.db")
    _source(db, {"token_file": "/t", "floor_hours": 6, "session_limit": 40, "segmentation": "task"})
    await _scan(db)
    assert passes[0]["floor_hours"] == 6 and passes[0]["session_limit"] == 40


async def test_a_failed_pass_marks_the_source_and_job_failed(tmp_path, monkeypatch):
    db = str(tmp_path / "t.db")
    _source(db)

    async def boom(job, db_path):
        raise RuntimeError("lake unreachable")
    monkeypatch.setattr(tubes_source_mod, "run_sync_tubes", boom)
    with pytest.raises(RuntimeError):
        await _scan(db)
    conn = get_connection(db)
    ws = conn.execute("SELECT last_status, last_error FROM watched_sources WHERE id='tubes1'").fetchone()
    assert ws["last_status"] == "error" and "lake unreachable" in ws["last_error"]
    assert conn.execute("SELECT status FROM jobs WHERE type='sync_tubes'").fetchone()[0] == "failed"
    conn.close()


async def test_worker_dispatches_sync_tubes_jobs(tmp_path, monkeypatch):
    """A sync_tubes job queued by hand (a backfill, a targeted rerun) runs too."""
    import src.main as main_mod
    import src.jobs.sync_tubes as sync_mod
    ran = []

    async def fake(job, db_path):
        ran.append(job["id"])
    monkeypatch.setattr(sync_mod, "run_sync_tubes", fake)
    await main_mod.handle_job({"id": "j1", "type": "sync_tubes", "config": "{}"}, str(tmp_path / "t.db"))
    assert ran == ["j1"]


# ── review of #146 ───────────────────────────────────────────────────────────────────────

async def test_seeded_spec_never_outranks_a_real_general_spec(tmp_path, passes):
    """The seed is version 0, so a simmered general spec (version >= 1) always wins, for this
    source and for every other ingest path in the workspace."""
    db = str(tmp_path / "t.db")
    _source(db)
    await _scan(db)
    conn = get_connection(db)
    assert conn.execute("SELECT version FROM specs WHERE id=?", (passes[0]["spec_id"],)).fetchone()[0] == 0
    conn.execute("INSERT INTO specs (id, domain_path, version, spec_content) VALUES ('simmered', NULL, 1, 'x')")
    conn.commit()
    conn.close()
    await _scan(db)
    assert passes[1]["spec_id"] == "simmered"


async def test_scheduled_passes_are_bounded_by_default(tmp_path, passes):
    """One scan must not hold the single worker loop for an hour: leftover sessions roll into
    the next pass."""
    db = str(tmp_path / "t.db")
    _source(db)
    await _scan(db)
    assert passes[0]["session_limit"] == tubes_source_mod.DEFAULT_SESSION_LIMIT


async def test_an_existing_tubes_collection_is_adopted(tmp_path, passes):
    db = str(tmp_path / "t.db")
    _source(db)
    conn = get_connection(db)
    conn.execute("INSERT INTO collections (id, name, path, root_path, kind, provenance_kind) "
                 "VALUES ('hand', 'Agent sessions', 'agent-sessions', 'https://tubes.example', 'tubes', 'agent_report')")
    conn.commit()
    conn.close()
    await _scan(db)
    assert passes[0]["collection_id"] == "hand"


async def test_a_collection_from_another_lake_is_refused(tmp_path, passes):
    db = str(tmp_path / "t.db")
    _source(db)
    conn = get_connection(db)
    conn.execute("INSERT INTO collections (id, name, path, root_path, kind) "
                 "VALUES ('other', 'x', 'x', 'https://other-lake.example', 'tubes')")
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="other-lake"):
        await _scan(db)
    assert passes == []


async def test_a_collection_id_that_is_not_a_tubes_collection_is_ignored(tmp_path, passes):
    db = str(tmp_path / "t.db")
    _source(db, {"token_file": "/t", "collection_id": "repo1"})
    conn = get_connection(db)
    conn.execute("INSERT INTO collections (id, name, path, root_path, kind) VALUES ('repo1', 'r', 'r', '/r', 'git_repo')")
    conn.commit()
    conn.close()
    await _scan(db)
    assert passes[0]["collection_id"] != "repo1"


async def test_missing_provenance_defaults_to_agent_report(tmp_path, passes):
    db = str(tmp_path / "t.db")
    _source(db, kind=None)
    await _scan(db)
    conn = get_connection(db)
    assert conn.execute("SELECT provenance_kind FROM collections WHERE id=?",
                        (passes[0]["collection_id"],)).fetchone()[0] == "agent_report"
    conn.close()


async def test_missing_token_file_is_a_clear_error(tmp_path, passes):
    db = str(tmp_path / "t.db")
    _source(db, {"aliases": {}})
    with pytest.raises(ValueError, match="token_file"):
        await _scan(db)
    assert passes == []


# ── CodeRabbit on #146 ───────────────────────────────────────────────────────────────────

async def test_a_configured_collection_from_another_lake_is_refused(tmp_path, passes):
    db = str(tmp_path / "t.db")
    _source(db, {"token_file": "/t", "collection_id": "lakeA"})
    conn = get_connection(db)
    conn.execute("INSERT INTO collections (id, name, path, root_path, kind) "
                 "VALUES ('lakeA', 'a', 'a', 'https://lake-a.example', 'tubes')")
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="lake-a"):
        await _scan(db)
    assert passes == []


async def test_a_config_change_made_during_the_scan_is_kept(tmp_path, passes):
    """Only collection_id is written back; a PATCH that landed after the scan read the source
    (here: a new token_file) survives."""
    db = str(tmp_path / "t.db")
    _source(db, {"token_file": "/old"})
    conn = get_connection(db)
    ws = conn.execute("SELECT * FROM watched_sources WHERE id='tubes1'").fetchone()
    stale = json.loads(ws["config_json"])
    conn.execute("UPDATE watched_sources SET config_json=? WHERE id='tubes1'",
                 (json.dumps({"token_file": "/new"}),))
    conn.commit()
    await tubes_source_mod.sync_tubes_source(conn, None, None, ws, stale, "tubes1")
    stored = json.loads(conn.execute("SELECT config_json FROM watched_sources WHERE id='tubes1'").fetchone()[0])
    conn.close()
    assert stored["token_file"] == "/new" and stored["collection_id"]
