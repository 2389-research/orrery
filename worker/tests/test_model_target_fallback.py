# ABOUTME: Per-noosphere fallback target: when the chosen target (e.g. LunaRoute) errors, times
# ABOUTME: out or returns nothing, the call runs on the fallback (e.g. local), with a cooldown.

import asyncio
import logging
from types import SimpleNamespace

import pytest

import src.model_targets as mt
from src.llm_concurrency import llm_concurrency
from src.model_targets import FallbackRelay, ModelRouter, load_targets


def _settings():
    return SimpleNamespace(summarization_model="gemma4:26b", classification_model="gemma4:26b",
                           extraction_model="gemma4:e4b", ollama_url="http://localhost:11434",
                           ollama_num_ctx=32768, ollama_keep_alive="30m")


class ReadTimeout(Exception):
    """Named like httpx's: a transport failure, i.e. the target is down."""


class _Status(Exception):
    def __init__(self, code):
        super().__init__(f"HTTP {code}")
        self.response = SimpleNamespace(status_code=code)


class _Relay:
    def __init__(self, name, *, fail=False, empty=False, delay=0.0, error=None):
        self.name, self.fail, self.empty, self.delay, self.calls = name, fail, empty, delay, []
        self.error = error

    def _answer(self, kw):
        self.calls.append(kw["model"])
        if self.error is not None:
            raise self.error
        if self.fail:
            raise ReadTimeout(f"{self.name} down")
        return SimpleNamespace(text="" if self.empty else f"{self.name}:{kw['model']}")

    async def complete(self, **kw):
        if self.delay:
            await asyncio.sleep(self.delay)
        return self._answer(kw)

    def complete_sync(self, **kw):
        return self._answer(kw)

    async def complete_structured(self, **kw):
        self.calls.append(kw["model"])
        if self.fail:
            raise ReadTimeout("down")
        return {} if self.empty else {"by": self.name}


CLOVER = {"summarization_target": "remote", "summarization_model": "deepseek-4.1-flash",
          "fallback_target": "local"}


def _resolve(entry, remote, local, role="summarization", targets=None):
    r = ModelRouter(_settings(), local_relay=local, summ_relay=remote, targets=targets or {})
    return r.resolve(role, entry, workspace="clover")


def test_no_fallback_configured_is_unchanged():
    local, remote = _Relay("local"), _Relay("remote")
    relay, model = _resolve({k: v for k, v in CLOVER.items() if k != "fallback_target"}, remote, local)
    assert relay is remote and model == "deepseek-4.1-flash"


def test_failure_runs_the_call_on_the_fallback_with_its_model(caplog):
    local, remote = _Relay("local"), _Relay("remote", fail=True)
    relay, model = _resolve(CLOVER, remote, local)
    assert isinstance(relay, FallbackRelay) and model == "deepseek-4.1-flash"
    with caplog.at_level(logging.WARNING):
        out = asyncio.run(relay.complete(model=model, max_tokens=10, messages=[]))
    assert out.text == "local:gemma4:26b"           # the local summarization model, not deepseek
    assert remote.calls == ["deepseek-4.1-flash"]
    assert "remote" in caplog.text and "local" in caplog.text


def test_an_empty_answer_also_falls_back():
    local, remote = _Relay("local"), _Relay("remote", empty=True)
    relay, model = _resolve(CLOVER, remote, local)
    assert asyncio.run(relay.complete(model=model, messages=[])).text == "local:gemma4:26b"


def test_a_slow_primary_falls_back_after_the_limit(monkeypatch):
    monkeypatch.setattr(mt, "FALLBACK_AFTER_SECONDS", 0.05)
    local, remote = _Relay("local"), _Relay("remote", delay=5)
    relay, model = _resolve(CLOVER, remote, local)
    assert asyncio.run(relay.complete(model=model, messages=[])).text == "local:gemma4:26b"


def test_during_the_cooldown_the_primary_is_skipped_then_retried(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(mt, "_now", lambda: now[0])
    local, remote = _Relay("local"), _Relay("remote", fail=True)
    relay, model = _resolve(CLOVER, remote, local)
    asyncio.run(relay.complete(model=model, messages=[]))
    asyncio.run(relay.complete(model=model, messages=[]))
    assert len(remote.calls) == 1 and len(local.calls) == 2     # second call skipped the primary
    # the breaker is per target, so a new job's relay skips it too
    relay2, _ = _resolve(CLOVER, remote, local)
    asyncio.run(relay2.complete(model=model, messages=[]))
    assert len(remote.calls) == 1
    now[0] += mt.FALLBACK_COOLDOWN_SECONDS + 1
    remote.fail = False
    assert asyncio.run(relay.complete(model=model, messages=[])).text == "remote:deepseek-4.1-flash"


def test_fallback_to_the_same_target_is_ignored():
    local, remote = _Relay("local"), _Relay("remote")
    relay, _ = _resolve(dict(CLOVER, fallback_target="remote"), remote, local)
    assert relay is remote


def test_fallback_model_can_be_set():
    local, remote = _Relay("local"), _Relay("remote", fail=True)
    relay, model = _resolve(dict(CLOVER, fallback_model="gemma4:e4b"), remote, local)
    assert asyncio.run(relay.complete(model=model, messages=[])).text == "local:gemma4:e4b"


def test_a_named_target_keeps_its_concurrency_behind_a_fallback(monkeypatch):
    monkeypatch.delenv("LLM_CONCURRENCY", raising=False)
    env = {"MODEL_TARGETS": "aibox2", "MODEL_TARGET_AIBOX2_BACKEND": "openai",
           "MODEL_TARGET_AIBOX2_GATEWAY_URL": "http://aibox02:8000/v1", "MODEL_TARGET_AIBOX2_API_KEY": "k",
           "MODEL_TARGET_AIBOX2_MODEL": "gemma4:26b", "MODEL_TARGET_AIBOX2_CONCURRENCY": "16"}
    relay, _ = _resolve({"model_target": "aibox2", "fallback_target": "local"}, None, _Relay("local"),
                        role="extraction", targets=load_targets(env))
    assert isinstance(relay, FallbackRelay) and llm_concurrency(relay) == 16


def test_an_unavailable_fallback_is_skipped():
    """remote as the fallback when no SUMMARIZATION_* relay exists: just the primary."""
    local = _Relay("local")
    env = {"MODEL_TARGETS": "aibox2", "MODEL_TARGET_AIBOX2_BACKEND": "openai",
           "MODEL_TARGET_AIBOX2_GATEWAY_URL": "http://a/v1", "MODEL_TARGET_AIBOX2_MODEL": "m"}
    relay, _ = _resolve({"model_target": "aibox2", "fallback_target": "remote"}, None, local,
                        targets=load_targets(env))
    assert not isinstance(relay, FallbackRelay)


def test_both_failing_raises_the_fallbacks_error():
    local, remote = _Relay("local", fail=True), _Relay("remote", fail=True)
    relay, model = _resolve(CLOVER, remote, local)
    with pytest.raises(ReadTimeout, match="local down"):
        asyncio.run(relay.complete(model=model, messages=[]))


# ── review of #148 ───────────────────────────────────────────────────────────────────────

def test_no_wall_clock_cutoff_by_default():
    """A healthy-but-slow call (an 8k-token facet batch) is waited for, not cut and redone on
    the local GPU; the relay's own timeout decides when the target has failed."""
    assert mt.FALLBACK_AFTER_SECONDS is None
    local, remote = _Relay("local"), _Relay("remote", delay=0.1)
    relay, model = _resolve(CLOVER, remote, local)
    assert asyncio.run(relay.complete(model=model, messages=[])).text == "remote:deepseek-4.1-flash"


def test_zero_or_negative_cutoff_means_none(monkeypatch):
    monkeypatch.setenv("MODEL_FALLBACK_AFTER_SECONDS", "0")
    assert mt._cutoff_from_env() is None
    monkeypatch.setenv("MODEL_FALLBACK_AFTER_SECONDS", "-5")
    assert mt._cutoff_from_env() is None
    monkeypatch.setenv("MODEL_FALLBACK_AFTER_SECONDS", "240")
    assert mt._cutoff_from_env() == 240.0


def test_a_request_error_falls_back_for_that_call_only():
    """A 400/404 (bad model name, context too long) or an empty answer isn't an outage: that
    call uses the fallback, but the target isn't put in cooldown for everyone else."""
    for remote in (_Relay("remote", error=_Status(400)), _Relay("remote", empty=True),
                   _Relay("remote", error=ValueError("bad"))):
        mt.reset_caches()
        local = _Relay("local")
        relay, model = _resolve(CLOVER, remote, local)
        asyncio.run(relay.complete(model=model, messages=[]))
        asyncio.run(relay.complete(model=model, messages=[]))
        assert len(remote.calls) == 2 and len(local.calls) == 2


def test_server_errors_and_rate_limits_start_the_cooldown():
    for err in (_Status(503), _Status(429), ReadTimeout("x"), TimeoutError()):
        mt.reset_caches()
        local, remote = _Relay("local"), _Relay("remote", error=err)
        relay, model = _resolve(CLOVER, remote, local)
        asyncio.run(relay.complete(model=model, messages=[]))
        asyncio.run(relay.complete(model=model, messages=[]))
        assert len(remote.calls) == 1, err


def test_cooldown_is_per_target_and_model():
    """One noosphere's model failing doesn't reroute another noosphere's working model on the
    same target."""
    local, remote = _Relay("local"), _Relay("remote", fail=True)
    relay, model = _resolve(CLOVER, remote, local)
    asyncio.run(relay.complete(model=model, messages=[]))
    other, other_model = _resolve(dict(CLOVER, summarization_model="other-model"), remote, local)
    remote.fail = False
    assert asyncio.run(other.complete(model=other_model, messages=[])).text == "remote:other-model"


def test_complete_sync_falls_back_too():
    """codesum and tracksum summarize through complete_sync."""
    local, remote = _Relay("local"), _Relay("remote", fail=True)
    relay, model = _resolve(CLOVER, remote, local)
    assert relay.complete_sync(model=model, messages=[]).text == "local:gemma4:26b"
    assert relay.complete_sync(model=model, messages=[]).text == "local:gemma4:26b"
    assert len(remote.calls) == 1


def test_an_empty_structured_answer_falls_back():
    local, remote = _Relay("local"), _Relay("remote", empty=True)
    relay, model = _resolve(CLOVER, remote, local)
    assert asyncio.run(relay.complete_structured(model=model, messages=[])) == {"by": "local"}


def test_concurrency_drops_to_the_fallbacks_during_cooldown(monkeypatch):
    """16 at once is for aibox2, not for the Spark's Ollama while aibox2 is down."""
    monkeypatch.delenv("LLM_CONCURRENCY", raising=False)
    env = {"MODEL_TARGETS": "aibox2", "MODEL_TARGET_AIBOX2_BACKEND": "openai",
           "MODEL_TARGET_AIBOX2_GATEWAY_URL": "http://aibox02:8000/v1", "MODEL_TARGET_AIBOX2_API_KEY": "k",
           "MODEL_TARGET_AIBOX2_MODEL": "gemma4:26b", "MODEL_TARGET_AIBOX2_CONCURRENCY": "16"}
    relay, model = _resolve({"model_target": "aibox2", "fallback_target": "local"}, None, _Relay("local"),
                            role="extraction", targets=load_targets(env))
    assert llm_concurrency(relay) == 16
    mt._DOWN_UNTIL[("aibox2", model)] = mt._now() + 100
    assert llm_concurrency(relay) == 1
