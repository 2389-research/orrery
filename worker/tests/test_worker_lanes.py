# ABOUTME: Worker lanes: WORKER_WORKSPACES / WORKER_EXCLUDE_WORKSPACES give each worker its own
# ABOUTME: noospheres, and a job claim succeeds only once, so two workers never run the same job.

import os

from src.config import get_settings
from src.db import get_connection, init_db
from src.jobs.runner import mark_job_running
import src.main as main_mod


def _layout(tmp_path, names=("default", "051e7d2a", "6c6c2fae"), legacy=True):
    base = tmp_path / "orrery.db"
    for n in names:
        d = tmp_path / "workspaces" / n
        d.mkdir(parents=True)
        init_db(str(d / "orrery.db"))
    if legacy:
        init_db(str(base))
    return str(base)


def _names(paths, base):
    return sorted("(legacy)" if p == base else os.path.basename(os.path.dirname(p)) for p in paths)


def test_no_lane_settings_means_every_noosphere(tmp_path):
    base = _layout(tmp_path)
    assert _names(main_mod.worker_dbs(base, "", ""), base) == ["(legacy)", "051e7d2a", "6c6c2fae", "default"]


def test_a_lane_worker_sees_only_its_noospheres(tmp_path):
    base = _layout(tmp_path)
    assert _names(main_mod.worker_dbs(base, "6c6c2fae", ""), base) == ["6c6c2fae"]
    assert _names(main_mod.worker_dbs(base, " 6c6c2fae , default ", ""), base) == ["6c6c2fae", "default"]


def test_the_main_worker_can_leave_a_noosphere_to_its_lane(tmp_path):
    base = _layout(tmp_path)
    assert _names(main_mod.worker_dbs(base, "", "6c6c2fae"), base) == ["(legacy)", "051e7d2a", "default"]


def test_lane_settings_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("WORKER_WORKSPACES", "6c6c2fae")
    monkeypatch.setenv("WORKER_EXCLUDE_WORKSPACES", "x")
    s = get_settings()
    assert s.worker_workspaces == "6c6c2fae" and s.worker_exclude_workspaces == "x"


def test_a_job_can_only_be_claimed_once(tmp_path):
    db = str(tmp_path / "t.db")
    init_db(db)
    conn = get_connection(db)
    conn.execute("INSERT INTO jobs (id, type, status) VALUES ('j1', 'scan_source', 'queued')")
    conn.commit()
    assert mark_job_running(conn, "j1") is True
    assert mark_job_running(conn, "j1") is False          # the other worker loses the race
    conn.execute("UPDATE jobs SET status='completed' WHERE id='j1'")
    conn.commit()
    assert mark_job_running(conn, "j1") is False          # never re-runs a finished job
    conn.close()
