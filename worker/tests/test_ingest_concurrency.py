# ABOUTME: Session ingest overlaps independent model calls up to the relay's concurrency
# ABOUTME: (new sessions and incremental re-derives), and stays strictly serial by default.

import asyncio

import src.jobs.ingest_meridian as mod
from tests.test_ingest_meridian import _setup, _Resp
from tests.test_ingest_meridian_incremental import BIG, _Growable


class _PeakRelay:
    in_flight = 0
    peak = 0
    calls = 0

    async def complete(self, model, max_tokens, messages):
        cls = type(self)
        cls.in_flight += 1
        cls.peak = max(cls.peak, cls.in_flight)
        cls.calls += 1
        n = cls.calls
        await asyncio.sleep(0.01)
        cls.in_flight -= 1
        return _Resp(f"Summary {n}.")

    @classmethod
    def from_settings(cls, settings, **kw): return cls()

    @classmethod
    def reset(cls):
        cls.in_flight = cls.peak = cls.calls = 0


def _run(monkeypatch, test_db, g):
    _, job = _setup(monkeypatch, test_db, g.fetch, relay=_PeakRelay)
    asyncio.run(mod.run_ingest_meridian(job, test_db))
    return job


def test_new_session_summaries_overlap_when_allowed(monkeypatch, test_db):
    monkeypatch.setenv("LLM_CONCURRENCY", "4")
    _PeakRelay.reset()
    _run(monkeypatch, test_db, _Growable(n=6))
    assert _PeakRelay.peak > 1


def test_default_is_strictly_serial(monkeypatch, test_db):
    monkeypatch.delenv("LLM_CONCURRENCY", raising=False)
    _PeakRelay.reset()
    _run(monkeypatch, test_db, _Growable(n=6))
    assert _PeakRelay.peak == 1


def test_incremental_rederive_overlaps_new_segments(monkeypatch, test_db):
    """The incremental path is what most agent-tubes passes run: several new sections of a
    live session must be summarized concurrently too, and only the new ones."""
    monkeypatch.setenv("LLM_CONCURRENCY", "4")
    g = _Growable(n=2)
    job = _run(monkeypatch, test_db, g)
    for i in range(5):
        g.append(f"new{i}{BIG}", f"r-new{i}")
    _PeakRelay.reset()
    asyncio.run(mod.run_ingest_meridian(job, test_db))
    assert _PeakRelay.calls == 5 + 1          # five new sections + one rollup
    assert _PeakRelay.peak > 1


# ── batch extraction ─────────────────────────────────────────────────────────────────────

import json  # noqa: E402
from types import SimpleNamespace  # noqa: E402


class _PeakExtractRelay:
    in_flight = peak = calls = 0

    @classmethod
    def from_settings(cls, settings, **kw): return cls()

    async def complete(self, model, max_tokens, messages, **kw):
        cls = type(self)
        cls.in_flight += 1
        cls.peak = max(cls.peak, cls.in_flight)
        cls.calls += 1
        await asyncio.sleep(0.01)
        cls.in_flight -= 1
        word = messages[0]["content"].rsplit("TEXT:\n", 1)[1].split("\n", 1)[0]
        return SimpleNamespace(text=json.dumps({"entities": [{"name": word.lower(), "type": "Thing"}]}))


def _extract(tmp_path, monkeypatch, concurrency):
    from tests.test_extract_batch_cooccurrence import _run, _seed
    from src.db import get_connection
    if concurrency:
        monkeypatch.setenv("LLM_CONCURRENCY", str(concurrency))
    else:
        monkeypatch.delenv("LLM_CONCURRENCY", raising=False)
    monkeypatch.setattr("tests.test_extract_batch_cooccurrence.FakeRelay", _PeakExtractRelay)
    _PeakExtractRelay.in_flight = _PeakExtractRelay.peak = _PeakExtractRelay.calls = 0
    db = str(tmp_path / f"x{concurrency}.db")
    _seed(db, n=10)
    asyncio.run(_run(db, monkeypatch))
    conn = get_connection(db)
    names = sorted(r[0] for r in conn.execute("SELECT canonical_name FROM entities"))
    conn.close()
    return names, _PeakExtractRelay.peak, _PeakExtractRelay.calls


def test_batch_extraction_overlaps_calls_and_writes_the_same_entities(tmp_path, monkeypatch):
    serial, peak1, calls1 = _extract(tmp_path, monkeypatch, 0)
    parallel, peak4, calls4 = _extract(tmp_path, monkeypatch, 4)
    assert peak1 == 1 and peak4 > 1
    assert calls1 == calls4 == 10            # prefetched responses are used, not re-requested
    assert parallel == serial and serial        # identical writes (the noise filter drops some names in both)


def test_identical_rollups_in_flight_share_one_call():
    """Review of e6bf52f: the per-pass rollup memo must hold under concurrency; two agents
    with the same child summaries cost one model call, as they did serially."""
    from src.llm_concurrency import bounded_gather
    _PeakRelay.reset()
    cache: dict = {}

    async def go():
        return await bounded_gather([lambda: mod._rollup(_PeakRelay(), "m", "ctx", ["a", "b"], cache)
                                     for _ in range(3)], 3)
    out = asyncio.run(go())
    assert _PeakRelay.calls == 1 and len(set(out)) == 1
