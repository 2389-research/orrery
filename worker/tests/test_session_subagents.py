# ABOUTME: Sessions record the sub-agents their agents spawned (type, task given, parent, spawning
# ABOUTME: task, time span) in session and task-leaf metadata, with no extra model calls.

import asyncio
import json

import src.jobs.ingest_meridian as mod
from src.db import get_connection
from tests.test_ingest_meridian import SK, _Resp, _setup
from tests.test_ingest_meridian_incremental import _CountingRelay

MAIN = {"agent_id": "main", "agent_type": None, "description": None, "parent_agent_id": None,
        "parent_tool_use_id": None}
# A Claude Task sub-agent: linked to the spawn call in main's first task.
EXPLORE = {"agent_id": "a1", "agent_type": "Explore", "description": "map the parser",
           "parent_agent_id": "main", "parent_tool_use_id": "tu1"}
# A sub-agent known only by its parent (pi / Codex report no spawn call): placed by time.
HELPER = {"agent_id": "b2", "agent_type": None, "description": None, "parent_agent_id": "main",
          "parent_tool_use_id": None}

BIG = "x" * 3000


def _rec(uuid, agent, typ, content, ts):
    return {"uuid": uuid, "agent_id": agent, "inherited": False, "sort_ts": ts, "seq": 1, "type": typ,
            "raw": {"type": typ, "uuid": uuid, "message": {"role": typ, "content": content}}}


def _task0():
    return [_rec("p1", "main", "user", "build the parser", "2026-12-01T10:00:00Z"),
            _rec("m1", "main", "assistant", [{"type": "text", "text": BIG},
                                             {"type": "tool_use", "id": "tu1", "name": "Task",
                                              "input": {"subagent_type": "Explore", "description": "map the parser"}}],
                 "2026-12-01T10:01:00Z"),
            _rec("s1", "a1", "assistant", [{"type": "text", "text": "explored " + BIG}], "2026-12-01T10:02:00Z"),
            _rec("s2", "a1", "assistant", [{"type": "text", "text": "done"}], "2026-12-01T10:04:00Z"),
            _rec("m2", "main", "user", [{"type": "tool_result", "tool_use_id": "tu1", "content": "map"}],
                 "2026-12-01T10:05:00Z")]


def _task1():
    return [_rec("p2", "main", "user", "now add tests", "2026-12-01T11:00:00Z"),
            _rec("m3", "main", "assistant", [{"type": "text", "text": "testing " + BIG}], "2026-12-01T11:01:00Z"),
            _rec("h1", "b2", "assistant", [{"type": "text", "text": "helping " + BIG}], "2026-12-01T11:05:00Z")]


class _Session:
    def __init__(self, agents, records, revision=2):
        self.agents, self.records, self.revision = agents, records, revision

    def fetch(self, path, params=None):
        session = {"session_key": SK, "revision": self.revision, "contributor": "n", "cwd": "/r",
                   "git_branch": "b", "lifecycle": "active", "started_at": "2026-12-01T10:00:00Z",
                   "last_activity_at": "2026-12-01T11:05:00Z", "rollup": {}}
        if path == "/v1/sessions":
            return {"items": [session], "has_more": False, "next_cursor": f"cur-{self.revision}"}
        if path.endswith("/agents"):
            return {"items": list(self.agents), "has_more": False}
        if path.endswith("/records"):
            return {"items": list(self.records), "has_more": False}
        return session


def _run(monkeypatch, test_db, s, job=None):
    if job is None:
        _, job = _setup(monkeypatch, test_db, s.fetch, relay=_CountingRelay)
        cfg = json.loads(job["config"])
        cfg["segmentation"] = "task"
        job["config"] = json.dumps(cfg)
    asyncio.run(mod.run_ingest_meridian(job, test_db))
    return job


def _session_meta(test_db):
    conn = get_connection(test_db)
    try:
        row = conn.execute("SELECT d.metadata FROM documents d JOIN document_collections dc ON dc.document_id=d.id "
                           "WHERE dc.role='group' AND dc.parent_path IS NULL AND d.invalid_at IS NULL").fetchone()
        return json.loads(row[0])
    finally:
        conn.close()


def _leaf_subagents(test_db):
    conn = get_connection(test_db)
    try:
        out = {}
        for (m,) in conn.execute("SELECT d.metadata FROM documents d JOIN document_collections dc ON "
                                 "dc.document_id=d.id WHERE dc.role='leaf' AND d.invalid_at IS NULL"):
            md = json.loads(m)
            out[(md["agent_id"], md["task"], md["phase"])] = md.get("subagents")
        return out
    finally:
        conn.close()


def test_session_lists_its_subagents_with_what_spawned_them(monkeypatch, test_db):
    s = _Session([MAIN, EXPLORE, HELPER], _task0() + _task1())
    _run(monkeypatch, test_db, s)
    meta = _session_meta(test_db)
    assert meta["subagent_count"] == 2
    by_id = {x["agent_id"]: x for x in meta["subagents"]}
    assert by_id["a1"] == {"agent_id": "a1", "agent_type": "Explore", "description": "map the parser",
                           "parent_agent_id": "main", "spawn_depth": 1, "task": 0,
                           "started_at": "2026-12-01 10:02:00", "ended_at": "2026-12-01 10:04:00"}
    assert by_id["b2"]["task"] == 1 and by_id["b2"]["parent_agent_id"] == "main"


def test_task_leaves_name_the_subagents_they_spawned(monkeypatch, test_db):
    s = _Session([MAIN, EXPLORE, HELPER], _task0() + _task1())
    _run(monkeypatch, test_db, s)
    leaves = _leaf_subagents(test_db)
    assert leaves[("main", 0, 0)] == ["a1"]
    assert leaves[("main", 1, 0)] == ["b2"]


def test_a_session_without_subagents_says_so(monkeypatch, test_db):
    s = _Session([MAIN], [r for r in _task0() if r["agent_id"] == "main"])
    _run(monkeypatch, test_db, s)
    meta = _session_meta(test_db)
    assert meta["subagents"] == [] and meta["subagent_count"] == 0
    assert all(v is None for v in _leaf_subagents(test_db).values())


def test_an_update_adds_new_subagents_without_resummarizing(monkeypatch, test_db):
    s = _Session([MAIN, EXPLORE], _task0())
    job = _run(monkeypatch, test_db, s)
    assert _session_meta(test_db)["subagent_count"] == 1
    _CountingRelay.calls = 0
    s.agents, s.records, s.revision = [MAIN, EXPLORE, HELPER], _task0() + _task1(), 3
    _run(monkeypatch, test_db, s, job)
    meta = _session_meta(test_db)
    assert meta["subagent_count"] == 2
    leaves = _leaf_subagents(test_db)
    assert leaves[("main", 0, 0)] == ["a1"] and leaves[("main", 1, 0)] == ["b2"]
    # only the new task and the rollup hit the model; task 0's summary is reused
    assert _CountingRelay.calls == 2


def test_a_reused_leaf_gets_a_subagent_it_learned_about_later(monkeypatch, test_db):
    """A Claude sub-agent still running has no link yet; once its spawn is linked, the leaf
    that spawned it says so even though its text (and summary) didn't change."""
    s = _Session([MAIN], [r for r in _task0() if r["agent_id"] == "main"])
    job = _run(monkeypatch, test_db, s)
    _CountingRelay.calls = 0
    s.agents, s.records, s.revision = [MAIN, EXPLORE], _task0(), 3
    _run(monkeypatch, test_db, s, job)
    assert _leaf_subagents(test_db)[("main", 0, 0)] == ["a1"]
