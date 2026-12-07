# ABOUTME: Tests for opt-in LLM call concurrency (bounded_gather + PrefetchRelay).
# ABOUTME: Order preservation, the in-flight cap, serial default, and prefetch cache hits/misses.
import asyncio

import pytest

from src.llm_concurrency import PrefetchRelay, bounded_gather, llm_concurrency


def test_default_concurrency_is_one(monkeypatch):
    monkeypatch.delenv("LLM_CONCURRENCY", raising=False)
    assert llm_concurrency() == 1
    monkeypatch.setenv("LLM_CONCURRENCY", "garbage")
    assert llm_concurrency() == 1
    monkeypatch.setenv("LLM_CONCURRENCY", "8")
    assert llm_concurrency() == 8


def test_bounded_gather_keeps_order_and_caps_in_flight():
    in_flight, peak = 0, 0

    async def work(i):
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.01 * (5 - i % 5))  # finish out of order
        in_flight -= 1
        return i

    out = asyncio.run(bounded_gather([lambda i=i: work(i) for i in range(20)], 4))
    assert out == list(range(20))
    assert peak == 4


def test_bounded_gather_limit_one_is_strictly_sequential():
    in_flight, peak = 0, 0

    async def work(i):
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0)
        in_flight -= 1
        return i

    assert asyncio.run(bounded_gather([lambda i=i: work(i) for i in range(5)], 1)) == list(range(5))
    assert peak == 1


class FakeRelay:
    def __init__(self, fail_on=()):
        self.calls = []
        self.fail_on = set(fail_on)

    async def complete(self, **kw):
        content = kw["messages"][0]["content"]
        self.calls.append(content)
        if content in self.fail_on:
            raise RuntimeError("boom")
        return f"resp:{content}"


def _call(content):
    return {"model": "m", "max_tokens": 10, "messages": [{"role": "user", "content": content}]}


def test_prefetch_relay_serves_cached_then_falls_through():
    async def go():
        real = FakeRelay()
        relay = PrefetchRelay(real)
        await relay.prefetch([_call("a"), _call("b"), _call("a")], 3)
        assert len(real.calls) == 3
        # duplicates are each served once from cache
        assert await relay.complete(**_call("a")) == "resp:a"
        assert await relay.complete(**_call("a")) == "resp:a"
        assert await relay.complete(**_call("b")) == "resp:b"
        assert len(real.calls) == 3
        # cache exhausted / never prefetched -> real call
        assert await relay.complete(**_call("a")) == "resp:a"
        assert await relay.complete(**_call("c")) == "resp:c"
        assert len(real.calls) == 5

    asyncio.run(go())


def test_prefetch_failure_is_retried_and_raised_by_sequential_pass():
    async def go():
        real = FakeRelay(fail_on={"bad"})
        relay = PrefetchRelay(real)
        await relay.prefetch([_call("ok"), _call("bad")], 2)  # does not raise
        assert await relay.complete(**_call("ok")) == "resp:ok"
        with pytest.raises(RuntimeError):
            await relay.complete(**_call("bad"))
        assert real.calls.count("bad") == 2

    asyncio.run(go())


# ── per-target concurrency (MODEL_TARGET_<N>_CONCURRENCY) ─────────────────────────────────

def _router_env():
    return {"MODEL_TARGETS": "aibox2", "MODEL_TARGET_AIBOX2_BACKEND": "openai",
            "MODEL_TARGET_AIBOX2_GATEWAY_URL": "http://aibox02:8000/v1", "MODEL_TARGET_AIBOX2_API_KEY": "k",
            "MODEL_TARGET_AIBOX2_MODEL": "gemma4:26b", "MODEL_TARGET_AIBOX2_CONCURRENCY": "16"}


def _settings():
    from types import SimpleNamespace
    return SimpleNamespace(summarization_model="s", classification_model="c", extraction_model="e",
                           ollama_url="http://localhost:11434", ollama_num_ctx=32768, ollama_keep_alive="30m")


def test_named_target_relay_carries_its_concurrency(monkeypatch):
    """The aibox2 relay runs CONCURRENCY calls at once; the local relay keeps LLM_CONCURRENCY
    (default 1), so pointing one noosphere at aibox2 doesn't flood the Spark's Ollama."""
    from src.model_targets import ModelRouter, load_targets
    monkeypatch.delenv("LLM_CONCURRENCY", raising=False)
    local = object()
    r = ModelRouter(_settings(), local_relay=local, targets=load_targets(_router_env()))
    aibox, _ = r.resolve("summarization", {"model_target": "aibox2"})
    assert llm_concurrency(aibox) == 16
    assert llm_concurrency(PrefetchRelay(aibox)) == 16
    assert llm_concurrency(local) == 1
    monkeypatch.setenv("LLM_CONCURRENCY", "4")
    assert llm_concurrency(local) == 4


def test_target_without_concurrency_uses_global_setting(monkeypatch):
    from src.model_targets import ModelRouter, load_targets
    env = {k: v for k, v in _router_env().items() if not k.endswith("CONCURRENCY")}
    monkeypatch.setenv("LLM_CONCURRENCY", "3")
    aibox, _ = ModelRouter(_settings(), local_relay=object(), targets=load_targets(env)).resolve(
        "extraction", {"model_target": "aibox2"})
    assert llm_concurrency(aibox) == 3


# ── review of e6bf52f ────────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _fresh_target_caches():
    from src import model_targets
    model_targets.reset_caches()
    yield
    model_targets.reset_caches()


def test_a_failure_cancels_the_calls_still_in_flight():
    """Serially a job stopped at the first failed call; concurrently the remaining calls must
    not keep hammering the GPU after the job has already failed."""
    finished = []

    async def slow(i):
        await asyncio.sleep(0.2)
        finished.append(i)

    async def boom():
        await asyncio.sleep(0.01)
        raise RuntimeError("timeout")

    async def go():
        with pytest.raises(RuntimeError):
            await bounded_gather([boom] + [lambda i=i: slow(i) for i in range(8)], 4)
        await asyncio.sleep(0.3)
    asyncio.run(go())
    assert finished == []
