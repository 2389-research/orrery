# ABOUTME: agent-tubes source: bundle parsing, stream->session identity, Codex/pi translation,
# ABOUTME: and the sync job (index, header deferral, incremental re-derive) against a fake lake.

import asyncio
import hashlib
import json
import uuid

import pytest

import src.jobs.ingest_meridian as ingest_mod
import src.jobs.sync_tubes as mod
from src.db import get_connection
from src.jobs.tubes_lake import LakePermanentError, Receipt, parse_bundle
from src.jobs.tubes_translate import identify, translate
from src.jobs.tubes_lake import Frame


def _h(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()[:16]


def _frame(s, o, line: dict | str, g=0, t=0, parts=1):
    raw = (line if isinstance(line, str) else json.dumps(line)).encode()
    if parts == 1:
        return json.dumps({"v": 1, "s": s, "g": g, "o": o, "t": t, "h": _h(raw), "p": 1}).encode() + b"\t" + raw
    n = len(raw) // parts + 1
    chunks = [raw[i:i + n] for i in range(0, len(raw), n)]
    return b"\n".join(json.dumps({"v": 1, "s": s, "g": g, "o": o, "t": t, "h": _h(raw), "p": len(chunks)}).encode()
                      + b"\t" + c for c in chunks)


def _bundle(*frames) -> bytes:
    return b"\n".join(frames) + b"\n"


# ── parsing ──────────────────────────────────────────────────────────────────────────────

def test_split_lines_rejoin_and_tabs_survive():
    line = {"type": "user", "message": {"content": "a\tb " + "x" * 50}}
    frames, bad = parse_bundle(_bundle(_frame("s1", 0, line, parts=3), _frame("s1", 1, {"k": 1})))
    assert bad == 0 and [f.o for f in frames] == [0, 1]
    assert json.loads(frames[0].raw) == line


def test_hash_mismatch_and_broken_group_are_unmergeable():
    good = _frame("s1", 0, {"k": "v" * 40}, parts=2).split(b"\n")
    tampered = good[1][:-1] + b"Z"
    frames, bad = parse_bundle(_bundle(good[0], tampered, _frame("s1", 1, {"ok": 1})))
    assert bad == 1 and [f.o for f in frames] == [1]


def test_compressed_body_is_permanent():
    with pytest.raises(LakePermanentError):
        parse_bundle(b"\x28\xb5\x2f\xfd....")


# ── identity + translation ───────────────────────────────────────────────────────────────

def _fr(s, o, line):
    raw = json.dumps(line).encode()
    return Frame(s, 0, o, 0, _h(raw), raw)


def test_codex_child_thread_is_a_subagent_of_its_parent():
    info = identify("codex", [_fr("cx", 0, {"type": "session_meta", "payload": {
        "id": "child", "cwd": "/r", "parent_thread_id": "parent"}})])
    assert (info.session_id, info.agent_id, info.cwd, info.provisional) == ("parent", "child", "/r", False)


def test_pi_parent_is_the_stem_of_its_session_file_path():
    info = identify("pi", [_fr("pi", 0, {"type": "session", "id": "kid", "cwd": "/r",
                                          "parentSession": "/x/2026-12-01T10:00:00_parentid.jsonl"})])
    assert (info.session_id, info.agent_id) == ("parentid", "kid")


def test_headerless_stream_is_provisional():
    info = identify("codex", [_fr("abcdef0123456789zz", 5, {"type": "response_item", "payload": {}})])
    assert info.provisional and info.session_id == "abcdef0123456789"


def test_codex_and_pi_lines_become_claude_shaped_records():
    cx = identify("codex", [_fr("cx", 0, {"type": "session_meta", "payload": {"id": "S", "cwd": "/r"}})])
    recs = translate("codex", [
        _fr("cx", 1, {"type": "response_item", "timestamp": "2026-12-01T10:00:00Z", "payload": {
            "type": "message", "role": "user", "content": [{"type": "input_text", "text": "fix the bug"}]}}),
        _fr("cx", 2, {"type": "response_item", "timestamp": "2026-12-01T10:00:01Z", "payload": {
            "type": "function_call", "call_id": "c1", "name": "shell", "arguments": "{\"cmd\": \"ls\"}"}}),
        _fr("cx", 3, {"type": "response_item", "payload": {"type": "reasoning", "encrypted_content": "zz"}}),
    ], cx)
    assert [r["raw"]["message"]["content"][0]["type"] for r in recs] == ["text", "tool_use"]
    assert recs[1]["raw"]["message"]["content"][0]["input"] == {"cmd": "ls"}
    assert recs[0]["raw"]["_tubes"] == {"agent": "codex", "s": "cx", "g": 0, "o": 1}
    pi = identify("pi", [_fr("pi", 0, {"type": "session", "id": "P", "cwd": "/r"})])
    out = translate("pi", [_fr("pi", 1, {"type": "message", "id": "m1", "timestamp": 1764583200000,
                                          "message": {"role": "toolResult", "toolCallId": "t1",
                                                      "content": "done", "isError": True}})], pi)
    block = out[0]["raw"]["message"]["content"][0]
    assert block == {"type": "tool_result", "tool_use_id": "t1", "content": "done", "is_error": True}
    assert out[0]["sort_ts"].startswith("2025-12-01T10:00:00")


# ── the sync job against a fake lake ─────────────────────────────────────────────────────

def _claude(uid, typ, content, ts, sid="sess-A", **extra):
    return {"type": typ, "uuid": uid, "sessionId": sid, "timestamp": ts, "cwd": "/repo/app",
            "message": {"role": typ, "content": content}, **extra}


class _Lake:
    def __init__(self):
        self.receipts: list[Receipt] = []
        self.bodies: dict[str, bytes] = {}
        self.raw_calls = 0

    def add(self, digest, agent, body, first_ts, uploader="michaelsugimura", host="mac"):
        self.receipts.append(Receipt(digest, uploader, agent, host, first_ts, first_ts + 1, len(body)))
        self.bodies[digest] = body

    def list_since(self, since_ms):
        return list(self.receipts)

    def raw(self, digest):
        self.raw_calls += 1
        return self.bodies[digest]


class _Resp:
    def __init__(self, text): self.text = text


class _Relay:
    calls = 0

    async def complete(self, model, max_tokens, messages, **kw):
        type(self).calls += 1
        return _Resp(f"Summary {type(self).calls}.")

    @classmethod
    def from_settings(cls, settings, **kw): return cls()


def _setup(monkeypatch, test_db, lake, tmp_path, **cfg):
    async def fake_classify(relay, title, excerpt, existing_taxonomy, model):
        return {"primary_domain": "software/agents", "secondary_domains": []}
    monkeypatch.setattr(ingest_mod, "classify_document", fake_classify)
    monkeypatch.setattr(mod, "Relay", _Relay)
    monkeypatch.setattr(mod, "LakeClient", lambda server, token: lake)
    monkeypatch.setattr(mod, "resolve_summarization", lambda *a, **k: (_Relay(), "m"))
    tok = tmp_path / "tok"
    tok.write_text("secret")
    cid = str(uuid.uuid4())
    conn = get_connection(test_db)
    conn.execute("INSERT INTO collections (id, name, path, root_path, kind, provenance_kind, document_count) "
                 "VALUES (?, 'org sessions', 'org sessions', 'https://lake', 'tubes', 'agent_report', 0)", (cid,))
    conn.commit(); conn.close()

    def job(**more):
        j = {"id": str(uuid.uuid4()), "type": "sync_tubes", "target": cid, "config": json.dumps({
            "collection_id": cid, "spec_id": "spec-x", "server": "https://lake", "token_file": str(tok),
            "aliases": {"michaelsugimura": "sugi"}, **cfg, **more})}
        c = get_connection(test_db)
        c.execute("INSERT INTO jobs (id, type, target, status, config) VALUES (?, ?, ?, 'running', ?)",
                  (j["id"], j["type"], cid, j["config"]))
        c.commit(); c.close()
        return j
    return cid, job


BIG = "x" * 5000   # each assistant reply is its own chunk at phase_chars=12000 once a few accumulate


def _q(test_db, sql, *a):
    c = get_connection(test_db)
    try:
        return c.execute(sql, a).fetchall()
    finally:
        c.close()


def test_sync_indexes_bundles_rebuilds_sessions_and_stores_no_lines(monkeypatch, test_db, tmp_path):
    lake = _Lake()
    # session A arrives in two bundles; a Codex continuation is listed BEFORE its header bundle
    lake.add("b1", "claude", _bundle(
        _frame("sA", 0, _claude("u1", "user", "build the parser", "2026-12-01T10:00:00Z")),
        _frame("sA", 1, _claude("u2", "assistant", [{"type": "text", "text": "1" + BIG}], "2026-12-01T10:01:00Z")),
        _frame("sA", 2, _claude("u3", "assistant", [{"type": "text", "text": "2" + BIG}], "2026-12-01T10:02:00Z")),
    ), first_ts=1000)
    lake.add("c2", "codex", _bundle(
        _frame("sX", 3, {"type": "response_item", "timestamp": "2026-12-01T11:00:02Z", "payload": {
            "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "ok"}]}}),
    ), first_ts=1500)
    lake.add("c1", "codex", _bundle(
        _frame("sX", 0, {"type": "session_meta", "payload": {"id": "cx-1", "cwd": "/repo/cli"}}),
        _frame("sX", 1, {"type": "response_item", "timestamp": "2026-12-01T11:00:00Z", "payload": {
            "type": "message", "role": "user", "content": [{"type": "input_text", "text": "add a flag"}]}}),
    ), first_ts=2000)
    cid, job = _setup(monkeypatch, test_db, lake, tmp_path)
    asyncio.run(mod.run_sync_tubes(job(), test_db))

    keys = {k for (k,) in _q(test_db, "SELECT session_key FROM tubes_sessions WHERE collection_id=?", cid)}
    # keyed by uploader (renaming someone must not split sessions); not provisional: header deferred
    assert keys == {"tubes:michaelsugimura@mac/sess-A", "tubes:michaelsugimura@mac/cx-1"}
    assert _q(test_db, "SELECT COUNT(*) FROM tubes_sessions WHERE dirty=1")[0][0] == 0
    assert {d for (d,) in _q(test_db, "SELECT digest FROM tubes_session_bundles WHERE session_key=?",
                             "tubes:michaelsugimura@mac/cx-1")} == {"c1", "c2"}
    groups = _q(test_db, "SELECT d.title, d.metadata FROM documents d JOIN document_collections dc "
                         "ON dc.document_id=d.id WHERE dc.role='group' AND json_extract(d.metadata,'$.session_key') "
                         "IS NOT NULL")
    meta = {json.loads(m)["session_key"]: json.loads(m) for _, m in groups}
    assert meta["tubes:michaelsugimura@mac/sess-A"]["contributor"] == "sugi"
    assert meta["tubes:michaelsugimura@mac/cx-1"]["cwd"] == "/repo/cli"
    # the index holds pointers only: no table carries line content
    for t in ("tubes_streams", "tubes_session_bundles", "tubes_sessions", "tubes_bundles"):
        dump = json.dumps([list(r) for r in _q(test_db, f"SELECT * FROM {t}")])
        assert "build the parser" not in dump and BIG[:100] not in dump


def test_new_lines_rederive_only_the_boundary_and_new_chunks(monkeypatch, test_db, tmp_path):
    lake = _Lake()
    first = [_frame("sA", 0, _claude("u0", "user", "do the big refactor", "2026-12-01T10:00:00Z"))]
    first += [_frame("sA", i, _claude(f"u{i}", "assistant", [{"type": "text", "text": f"{i}" + BIG}],
                                      f"2026-12-01T10:0{i}:00Z")) for i in range(1, 6)]
    lake.add("b1", "claude", _bundle(*first), first_ts=1000)
    cid, job = _setup(monkeypatch, test_db, lake, tmp_path)
    _Relay.calls = 0
    asyncio.run(mod.run_sync_tubes(job(), test_db))
    leaves1 = _q(test_db, "SELECT COUNT(*) FROM meridian_segments WHERE session_key='tubes:michaelsugimura@mac/sess-A'")[0][0]
    calls1 = _Relay.calls
    assert leaves1 >= 2

    # an hour later: more lines for the same task land in a new bundle
    more = [_frame("sA", i, _claude(f"u{i}", "assistant", [{"type": "text", "text": f"{i}" + BIG}],
                                    f"2026-12-01T11:0{i - 6}:00Z")) for i in range(6, 9)]
    lake.add("b2", "claude", _bundle(*more), first_ts=5000)
    _Relay.calls = 0
    asyncio.run(mod.run_sync_tubes(job(), test_db))
    leaves2 = _q(test_db, "SELECT COUNT(*) FROM meridian_segments WHERE session_key='tubes:michaelsugimura@mac/sess-A'")[0][0]
    new_chunks = leaves2 - leaves1
    # boundary chunk + the new chunks + one rollup call (a one-agent session's agent and session
    # rollups summarize the same children, and the ingest caches that); finished chunks reused
    assert new_chunks >= 1
    assert _Relay.calls == (new_chunks + 1) + 1 and _Relay.calls < calls1 + new_chunks
    # nothing new in the lake: a third pass touches nothing
    _Relay.calls = 0
    asyncio.run(mod.run_sync_tubes(job(), test_db))
    assert _Relay.calls == 0


def test_claude_subagent_links_to_its_spawning_tool_use(monkeypatch, test_db, tmp_path):
    lake = _Lake()
    lake.add("b1", "claude", _bundle(
        _frame("sA", 0, _claude("u0", "user", "investigate the crash", "2026-12-01T10:00:00Z")),
        _frame("sA", 1, _claude("u1", "assistant", [{"type": "tool_use", "id": "tu1", "name": "Task", "input": {
            "subagent_type": "Explore", "description": "find the crash site", "prompt": "look"}}],
            "2026-12-01T10:00:01Z")),
        _frame("sB", 0, _claude("s1", "assistant", [{"type": "text", "text": "sub work " * 300}],
                                "2026-12-01T10:00:02Z", isSidechain=True, agentId="agentX")),
        _frame("sA", 2, _claude("u2", "user", [{"type": "tool_result", "tool_use_id": "tu1", "content": "found"}],
                                "2026-12-01T10:00:03Z", toolUseResult={"agentId": "agentX", "status": "completed"})),
    ), first_ts=1000)
    cid, job = _setup(monkeypatch, test_db, lake, tmp_path)
    c = get_connection(test_db)
    session, agents, records = None, None, None
    try:
        from src.jobs.sync_tubes import FrameCache, assemble_session, index_new_bundles
        cache = FrameCache(lake)
        index_new_bundles(c, lake, cid, cache, aliases={}, since_ms=0)
        session, agents, records = assemble_session(c, cid, "tubes:michaelsugimura@mac/sess-A", cache)
    finally:
        c.close()
    sub = next(a for a in agents if a["agent_id"] == "agentX")
    assert sub["parent_tool_use_id"] == "tu1" and sub["agent_type"] == "Explore"
    assert sub["description"] == "find the crash site"
    assert [r["seq"] for r in records] == list(range(len(records)))
    assert session["cwd"] == "/repo/app" and session["revision"] in (2, 3)   # 1 bundle, *2 + ended bit


def test_child_whose_parent_has_no_lines_is_not_folded_away(monkeypatch, test_db, tmp_path):
    """A pi child session whose parent's own log isn't in the lake window must still produce
    units: folding it into an empty parent would drop all of its work."""
    lake = _Lake()
    lake.add("p1", "pi", _bundle(
        _frame("kid", 0, {"type": "session", "id": "kid", "cwd": "/r", "parentSession": "/x/t_parent.jsonl"}),
        _frame("kid", 1, {"type": "message", "id": "m1", "timestamp": "2026-12-01T10:00:00Z",
                          "message": {"role": "user", "content": "port the parser"}}),
        _frame("kid", 2, {"type": "message", "id": "m2", "timestamp": "2026-12-01T10:00:05Z",
                          "message": {"role": "assistant", "content": [{"type": "text", "text": "done " * 800}]}}),
    ), first_ts=1000)
    cid, job = _setup(monkeypatch, test_db, lake, tmp_path)
    from src.jobs.sync_tubes import FrameCache, assemble_session, index_new_bundles
    from src.jobs.ingest_meridian import _units
    c = get_connection(test_db)
    try:
        cache = FrameCache(lake)
        index_new_bundles(c, lake, cid, cache, aliases={}, since_ms=0)
        _, agents, records = assemble_session(c, cid, "tubes:michaelsugimura@mac/parent", cache)
    finally:
        c.close()
    kid = next(a for a in agents if a["agent_id"] == "kid")
    assert kid["parent_agent_id"] is None
    assert _units(agents, records, "task"), "the child's work must become units"


# ── review fixes ─────────────────────────────────────────────────────────────────────────

from src.jobs import sync_tubes as st_mod
from src.jobs.tubes_lake import LakeAuthError, LakeClient, LakeTransientError
from src.jobs.tubes_translate import norm_ts


def _index(test_db, cid, lake, **kw):
    c = get_connection(test_db)
    try:
        return st_mod.index_new_bundles(c, lake, cid, st_mod.FrameCache(lake), aliases={}, since_ms=0, **kw)
    finally:
        c.close()


def _one(sid, uid, ts, text="hello"):
    return _frame(sid, 0, _claude(uid, "assistant", [{"type": "text", "text": text}], ts, sid=sid))


def test_one_refused_bundle_does_not_stop_the_pass(monkeypatch, test_db, tmp_path):
    lake = _Lake()
    lake.add("bad", "claude", _bundle(_one("s1", "u1", "2026-12-01T10:00:00Z")), first_ts=1, host="h1")
    lake.add("good", "claude", _bundle(_one("s2", "u2", "2026-12-01T10:00:00Z")), first_ts=2, host="h2")
    real_raw = lake.raw
    lake.raw = lambda d: (_ for _ in ()).throw(LakeAuthError("403")) if d == "bad" else real_raw(d)
    lake.probe = lambda: None            # the token still lists: the refusal is that bundle's
    cid, _ = _setup(monkeypatch, test_db, lake, tmp_path)
    st = _index(test_db, cid, lake)
    assert st["indexed"] == 1 and st["failed"] == 1
    lake.probe = lambda: (_ for _ in ()).throw(LakeAuthError("401"))   # a revoked token does stop it
    with pytest.raises(LakeAuthError):
        _index(test_db, cid, lake)


def test_quarantined_and_unsupported_bundles_are_not_marked(monkeypatch, test_db, tmp_path):
    lake = _Lake()
    lake.add("q", "claude", _bundle(_one("s1", "u1", "2026-12-01T10:00:00Z")), first_ts=1)
    lake.receipts[-1].quarantine = True
    lake.add("x", "gemini", _bundle(_one("s2", "u2", "2026-12-01T10:00:00Z")), first_ts=2)
    cid, _ = _setup(monkeypatch, test_db, lake, tmp_path)
    st = _index(test_db, cid, lake)
    assert st["skipped"] == 2 and lake.raw_calls == 0
    assert _q(test_db, "SELECT COUNT(*) FROM tubes_bundles")[0][0] == 0   # re-read if released later


def test_a_failed_bundle_blocks_its_uploader_host_for_the_pass(monkeypatch, test_db, tmp_path):
    """The failed bundle may hold a Codex header; indexing the continuation now would file the
    stream under a stand-in session forever."""
    lake = _Lake()
    lake.add("hdr", "codex", _bundle(
        _frame("cx", 0, {"type": "session_meta", "payload": {"id": "real", "cwd": "/r"}})), first_ts=1)
    lake.add("cont", "codex", _bundle(_frame("cx", 1, {"type": "response_item", "payload": {
        "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "x"}]}})), first_ts=2)
    real_raw, fails = lake.raw, {"n": 1}
    def flaky(d):
        if d == "hdr" and fails["n"]:
            fails["n"] -= 1
            raise LakeTransientError("503")
        return real_raw(d)
    lake.raw = flaky
    cid, _ = _setup(monkeypatch, test_db, lake, tmp_path)
    st = _index(test_db, cid, lake)
    assert st["failed"] == 1 and st["blocked"] == 1 and st["indexed"] == 0
    _index(test_db, cid, lake)            # next pass: header lands first, continuation follows
    assert _q(test_db, "SELECT DISTINCT session_key FROM tubes_streams")[0][0] == "tubes:michaelsugimura@mac/real"


def test_a_lake_outage_stops_the_pass_without_condemning_bundles(monkeypatch, test_db, tmp_path):
    lake = _Lake()
    for i in range(8):
        lake.add(f"b{i}", "claude", _bundle(_one(f"s{i}", f"u{i}", "2026-12-01T10:00:00Z")),
                 first_ts=i, host=f"h{i}")
    lake.raw = lambda d: (_ for _ in ()).throw(LakeTransientError("503"))
    cid, _ = _setup(monkeypatch, test_db, lake, tmp_path)
    with pytest.raises(st_mod.LakeDown):
        _index(test_db, cid, lake)
    assert _q(test_db, "SELECT COUNT(*) FROM tubes_bundles WHERE status='dead'")[0][0] == 0


def test_quiet_session_is_redone_once_as_ended(monkeypatch, test_db, tmp_path):
    lake = _Lake()
    lake.add("b1", "claude", _bundle(
        _frame("sA", 0, _claude("u1", "user", "build it", "2026-12-01T10:00:00Z")),
        _frame("sA", 1, _claude("u2", "assistant", [{"type": "text", "text": "ok " * 2000}], "2026-12-01T10:01:00Z")),
    ), first_ts=1)
    lake.receipts[-1].last_ts = 1764583260000   # 2026-12-01T10:01:00Z
    cid, job = _setup(monkeypatch, test_db, lake, tmp_path)
    t = 1764583260000
    asyncio.run(mod.run_sync_tubes(job(until_ms=t + 60_000), test_db))      # live
    assert _q(test_db, "SELECT lifecycle FROM meridian_sessions")[0][0] == "active"
    _Relay.calls = 0
    asyncio.run(mod.run_sync_tubes(job(until_ms=t + 3 * 3600_000), test_db))   # 3h later, no new lines
    assert tuple(_q(test_db, "SELECT lifecycle, classified_final FROM meridian_sessions")[0]) == ("ended", 1)
    assert _Relay.calls == 0                 # finished chunks and rollups reused; only reclassified
    asyncio.run(mod.run_sync_tubes(job(until_ms=t + 4 * 3600_000), test_db))
    assert _q(test_db, "SELECT dirty FROM tubes_sessions")[0][0] == 0    # not re-dirtied again


def test_missing_bundle_holds_the_session_until_attempts_run_out(monkeypatch, test_db, tmp_path):
    lake = _Lake()
    lake.add("b1", "claude", _bundle(_one("sA", "u1", "2026-12-01T10:00:00Z", "first " * 400)), first_ts=1)
    lake.add("b2", "claude", _bundle(_frame("sA", 1, _claude("u2", "assistant", [{"type": "text",
             "text": "second " * 400}], "2026-12-01T10:05:00Z", sid="sA"))), first_ts=2)
    cid, job = _setup(monkeypatch, test_db, lake, tmp_path)
    _index(test_db, cid, lake)
    del lake.bodies["b1"]
    real_raw = lake.raw
    lake.raw = lambda d: (_ for _ in ()).throw(LakeTransientError("gone?")) if d == "b1" else real_raw(d)
    for _ in range(st_mod.BUILD_WITHOUT_MISSING_AFTER):
        asyncio.run(mod.run_sync_tubes(job(), test_db))
        assert _q(test_db, "SELECT COUNT(*) FROM meridian_sessions")[0][0] == 0     # held, not partial
    asyncio.run(mod.run_sync_tubes(job(), test_db))
    assert _q(test_db, "SELECT COUNT(*) FROM meridian_sessions")[0][0] == 1         # then built without


def test_running_claude_subagent_is_held_under_main_until_linked(monkeypatch, test_db, tmp_path):
    lake = _Lake()
    lake.add("b1", "claude", _bundle(
        _frame("sA", 0, _claude("u0", "user", "investigate", "2026-12-01T10:00:00Z")),
        _frame("sB", 0, _claude("s1", "assistant", [{"type": "text", "text": "sub " * 500}],
                                "2026-12-01T10:00:02Z", isSidechain=True, agentId="agentX")),
    ), first_ts=1)
    lake.receipts[-1].last_ts = 1764583202000   # 2026-12-01T10:00:02Z
    cid, _ = _setup(monkeypatch, test_db, lake, tmp_path)
    c = get_connection(test_db)
    try:
        cache = st_mod.FrameCache(lake)
        st_mod.index_new_bundles(c, lake, cid, cache, aliases={}, since_ms=0)
        sk = "tubes:michaelsugimura@mac/sess-A"
        live = st_mod.assemble_session(c, cid, sk, cache, now_ms=1764583300000)[1]
        done = st_mod.assemble_session(c, cid, sk, cache, now_ms=1764583300000 + 3 * 3600_000)[1]
    finally:
        c.close()
    x_live = next(a for a in live if a["agent_id"] == "agentX")
    x_done = next(a for a in done if a["agent_id"] == "agentX")
    assert x_live["parent_agent_id"] == "main" and x_live["link_pending"]
    assert not x_done.get("parent_agent_id")            # session ended unlinked: a root after all


def test_garbage_timestamps_do_not_crash_and_sort_fixed_width():
    assert norm_ts(1e17) == "" and norm_ts(10**30) == "" and norm_ts("not a time") == ""
    a, b = norm_ts("2026-12-01T10:00:00Z"), norm_ts("2026-12-01T10:00:00.5Z")
    assert a < b and a.endswith(".000000Z")


def test_lake_client_url_check_and_redirect_token_stripping():
    for bad in ("http://lake.example", "http://localhost.evil.com", "http://localhost@evil.com",
                "https://user:pw@lake.example", "ftp://lake"):
        with pytest.raises(ValueError):
            LakeClient(bad, "t")
    LakeClient("https://lake.example", "t"); LakeClient("http://127.0.0.1:9", "t")
    import urllib.request
    from src.jobs.tubes_lake import _NoCredsAcrossHosts
    h = _NoCredsAcrossHosts()
    req = urllib.request.Request("https://lake.example/v1/bundles/x/raw", headers={"Authorization": "Bearer t"})
    other = h.redirect_request(req, None, 302, "Found", {}, "https://blobs.example/x")
    same = h.redirect_request(req, None, 302, "Found", {}, "https://lake.example/y")
    assert not other.has_header("Authorization") and same.has_header("Authorization")


def test_a_second_tubes_collection_in_one_workspace_is_refused(monkeypatch, test_db, tmp_path):
    lake = _Lake()
    cid, job = _setup(monkeypatch, test_db, lake, tmp_path)
    c = get_connection(test_db)
    c.execute("INSERT INTO collections (id, name, path, root_path, kind, provenance_kind, document_count) "
              "VALUES ('other', 'o', 'o', 'https://lake', 'tubes', 'agent_report', 0)")
    c.commit(); c.close()
    with pytest.raises(RuntimeError, match="one per workspace"):
        asyncio.run(mod.run_sync_tubes(job(), test_db))
