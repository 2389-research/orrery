# ABOUTME: Tests for named model targets and the per-noosphere (target, model) choice per role,
# ABOUTME: including the fallbacks: unknown/unbuildable targets and missing registries run locally.

import json
import logging
from types import SimpleNamespace

from src.model_targets import ROLES, ModelRouter, choose, load_targets, registry_entry

AIBOX = {
    "MODEL_TARGETS": "aibox2",
    "MODEL_TARGET_AIBOX2_BACKEND": "openai",
    "MODEL_TARGET_AIBOX2_GATEWAY_URL": "http://aibox02:8000/v1",
    "MODEL_TARGET_AIBOX2_API_KEY": "k",
    "MODEL_TARGET_AIBOX2_MODEL": "gemma4:26b",
    "MODEL_TARGET_AIBOX2_CONCURRENCY": "16",
}


def _settings():
    return SimpleNamespace(summarization_model="sum-m", classification_model="cls-m",
                           extraction_model="ext-m", ollama_url="http://localhost:11434",
                           ollama_num_ctx=32768, ollama_keep_alive="30m")


LOCAL, REMOTE = object(), object()


def test_load_targets_parses_named_target():
    t = load_targets(AIBOX)
    assert t["aibox2"].model == "gemma4:26b"
    assert t["aibox2"].concurrency == 16
    assert t["aibox2"].gateway_url == "http://aibox02:8000/v1"


def test_target_missing_url_is_skipped_with_warning(caplog):
    env = {k: v for k, v in AIBOX.items() if k != "MODEL_TARGET_AIBOX2_GATEWAY_URL"}
    with caplog.at_level(logging.WARNING):
        t = load_targets(env)
    assert "aibox2" not in t
    assert "aibox2" in caplog.text


def test_reserved_names_rejected():
    assert load_targets({"MODEL_TARGETS": "local,remote"}) == {}


def test_choose_precedence():
    assert choose(None, "extraction") == ("local", None)
    assert choose({"model_target": "aibox2"}, "classification") == ("aibox2", None)
    assert choose({"model_target": "aibox2", "summarization_target": "remote",
                   "summarization_model": "deepseek-4.1-flash"}, "summarization") == ("remote", "deepseek-4.1-flash")
    assert choose({"summarization_target": "remote"}, "classification") == ("local", None)


def test_registry_entry_missing_or_corrupt(tmp_path):
    assert registry_entry(str(tmp_path / "nope.json"), "ws1") is None
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    assert registry_entry(str(bad), "ws1") is None
    as_dict = tmp_path / "dict.json"
    as_dict.write_text(json.dumps({"id": "ws1"}))
    assert registry_entry(str(as_dict), "ws1") is None
    good = tmp_path / "good.json"
    good.write_text(json.dumps([{"id": "ws0"}, {"id": "ws1", "model_target": "aibox2"}]))
    assert registry_entry(str(good), "ws1") == {"id": "ws1", "model_target": "aibox2"}


def test_router_defaults_preserve_today():
    s = _settings()
    r = ModelRouter(s, local_relay=LOCAL, summ_relay=REMOTE, targets={})
    for role in ROLES:
        assert r.resolve(role, None) == (LOCAL, getattr(s, f"{role}_model"))


def test_router_named_target_builds_once():
    r = ModelRouter(_settings(), local_relay=LOCAL, targets=load_targets(AIBOX))
    a = r.resolve("classification", {"model_target": "aibox2"})
    b = r.resolve("extraction", {"model_target": "aibox2"})
    assert a[0] is b[0] and a[0] is not LOCAL
    assert a[0]._backend == "openai"
    assert a[1] == "gemma4:26b" and b[1] == "gemma4:26b"
    assert r.resolve("extraction", {"model_target": "aibox2", "extraction_model": "x"})[1] == "x"


def test_router_unknown_target_falls_back(caplog):
    s = _settings()
    r = ModelRouter(s, local_relay=LOCAL, targets=load_targets(AIBOX))
    with caplog.at_level(logging.WARNING):
        out = r.resolve("extraction", {"model_target": "aibx2"}, workspace="ws-typo")
    assert out == (LOCAL, s.extraction_model)
    assert "aibx2" in caplog.text and "ws-typo" in caplog.text


def test_router_unbuildable_target_falls_back(caplog):
    s = _settings()
    env = dict(AIBOX, MODEL_TARGET_AIBOX2_BACKEND="nope")
    r = ModelRouter(s, local_relay=LOCAL, targets=load_targets(env))
    with caplog.at_level(logging.WARNING):
        assert r.resolve("classification", {"model_target": "aibox2"}) == (LOCAL, s.classification_model)
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert r.resolve("classification", {"model_target": "aibox2"}) == (LOCAL, s.classification_model)
    assert "could not build" not in caplog.text      # the build failure is cached, logged once


def test_remote_without_summarization_relay_falls_back(caplog):
    s = _settings()
    r = ModelRouter(s, local_relay=LOCAL, summ_relay=None, targets={})
    with caplog.at_level(logging.WARNING):
        assert r.resolve("classification", {"classification_target": "remote"}, workspace="w") == \
            (LOCAL, s.classification_model)
    assert "remote" in caplog.text


# ── PR #145 review ───────────────────────────────────────────────────────────────────────

def test_target_without_model_is_skipped(caplog):
    """Without _MODEL the global local model names would be sent to the target and every call
    would fail; treat it as not configured."""
    env = {k: v for k, v in AIBOX.items() if k != "MODEL_TARGET_AIBOX2_MODEL"}
    with caplog.at_level(logging.WARNING):
        assert "aibox2" not in load_targets(env)
    assert "MODEL" in caplog.text


def test_unknown_backend_is_skipped(caplog):
    with caplog.at_level(logging.WARNING):
        assert "aibox2" not in load_targets(dict(AIBOX, MODEL_TARGET_AIBOX2_BACKEND="opnai"))
    assert "opnai" in caplog.text


def test_repr_hides_api_key():
    assert "k'" not in repr(load_targets(AIBOX)["aibox2"]) and "api_key" not in repr(load_targets(AIBOX)["aibox2"])


def test_fallback_warning_logged_once_per_workspace_role_target(caplog):
    r = ModelRouter(_settings(), local_relay=LOCAL, targets={})
    with caplog.at_level(logging.WARNING):
        for _ in range(4):
            r.resolve("extraction", {"model_target": "aibx2"}, workspace="w1")
    assert caplog.text.count("aibx2") == 1


def test_remote_relay_from_env_is_built_once():
    import src.model_targets as mt
    env = {"SUMMARIZATION_BACKEND": "openai", "SUMMARIZATION_GATEWAY_URL": "https://gw.example/v1",
           "SUMMARIZATION_GATEWAY_API_KEY": "k"}
    a = mt.cached_remote_relay(env, _settings())
    b = mt.cached_remote_relay(env, _settings())
    assert a is b and a._backend == "openai"
    assert mt.cached_remote_relay({}, _settings()) is None


def test_ollama_target_posts_to_its_own_url():
    """CodeRabbit on #145: an ollama-backend target must use its own GATEWAY_URL as the Ollama
    address, not the global OLLAMA_URL (the relay ignores gateway_url for ollama)."""
    env = {"MODEL_TARGETS": "gpu2", "MODEL_TARGET_GPU2_BACKEND": "ollama",
           "MODEL_TARGET_GPU2_GATEWAY_URL": "http://gpu2:11434", "MODEL_TARGET_GPU2_MODEL": "gemma4:26b"}
    r = ModelRouter(_settings(), local_relay=LOCAL, targets=load_targets(env))
    relay, model = r.resolve("extraction", {"model_target": "gpu2"})
    assert relay._ollama_url == "http://gpu2:11434" and model == "gemma4:26b"
