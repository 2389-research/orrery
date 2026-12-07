# ABOUTME: Named model targets (local, remote, MODEL_TARGETS=...) and each noosphere's choice of
# ABOUTME: target + model for summaries, classification and extraction. Mirrored in the orchestrator.

"""Where a noosphere's model work runs.

Targets are global config (URLs and keys never live in the registry):

- ``local``: the main relay and the global models (today's behaviour)
- ``remote``: the SUMMARIZATION_* relay (today's per-noosphere "remote")
- named targets from ``MODEL_TARGETS=aibox2,...`` with ``MODEL_TARGET_<N>_BACKEND``,
  ``_GATEWAY_URL``, ``_API_KEY``, ``_MODEL`` and optional ``_REASONING_EFFORT``,
  ``_TIMEOUT_SECONDS``, ``_CONCURRENCY`` (calls in flight at once; see llm_concurrency)

A noosphere's registry entry picks one per role: the role's own field
(``summarization_target`` / ``classification_target`` / ``extraction_target``), else the
``model_target`` shorthand, else ``local``. The model is the role's ``*_model``, else the
target's ``_MODEL``, else the global one. An unknown or unbuildable target runs locally with a
warning: model work is never dropped because of a config mistake.

A noosphere can also name a ``fallback_target`` (optional ``fallback_model``, for every role):
when a call to its chosen target fails or returns nothing, that call runs on the fallback. If the
failure looks like an outage (timeout, connection error, 429, 5xx), the target + model is skipped
for FALLBACK_COOLDOWN_SECONDS before it is tried again, so an outage costs one slow call, not one
per call; a request error (400/404, an empty answer) falls back for that call only. There is no
wall-clock cutoff unless MODEL_FALLBACK_AFTER_SECONDS is set: the target's own relay timeout
decides. Clover, for instance, runs summaries on ``remote`` (LunaRoute) with
``fallback_target: local``.

Stdlib + orrery_relay only, so the orchestrator can carry a byte-identical copy.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Mapping

from orrery_relay import Relay

try:  # the relay's own list of backends, so an unbuildable target is caught at load
    from orrery_relay.relay import RELAY_BACKENDS
except ImportError:  # pragma: no cover
    RELAY_BACKENDS = ("gateway", "bedrock", "ollama", "openai")

logger = logging.getLogger("model_targets")

ROLES: tuple[str, ...] = ("summarization", "classification", "extraction")
RESERVED = {"local", "remote"}


@dataclass(frozen=True)
class TargetConfig:
    name: str
    backend: str
    gateway_url: str
    api_key: str = field(repr=False)   # never in a repr, log line or assertion diff
    model: str = ""
    reasoning_effort: str = ""
    timeout_seconds: float = 0.0
    concurrency: int = 0


def _env_key(name: str, field: str) -> str:
    return f"MODEL_TARGET_{name.upper().replace('-', '_')}_{field}"


def _num(raw: str, kind, name: str, field: str):
    try:
        return kind(raw) if raw else kind()
    except ValueError:
        logger.warning("model target %r: %s=%r is not a number; ignoring it", name, field, raw)
        return kind()


def load_targets(env: Mapping[str, str]) -> dict[str, TargetConfig]:
    """Named targets from the environment. A target missing its backend, URL or model, or
    naming a backend the relay doesn't know, is skipped (with a warning), so a half-written
    config can't route work into a dead end. (Without a model, the global local model names
    would be sent to the target and every call would fail.)"""
    out: dict[str, TargetConfig] = {}
    for raw in (env.get("MODEL_TARGETS") or "").split(","):
        name = raw.strip().lower()
        if not name:
            continue
        if name in RESERVED:
            logger.warning("MODEL_TARGETS names %r, which is built in; ignoring it", name)
            continue
        get = lambda f: (env.get(_env_key(name, f)) or "").strip()  # noqa: E731
        backend, url, model = get("BACKEND"), get("GATEWAY_URL"), get("MODEL")
        missing = [k for k, v in (("BACKEND", backend), ("GATEWAY_URL", url), ("MODEL", model)) if not v]
        if missing:
            logger.warning("model target %r is missing %s; it is not available", name, " and ".join(missing))
            continue
        if backend not in RELAY_BACKENDS:
            logger.warning("model target %r: unknown backend %r (use one of %s); it is not available",
                           name, backend, ", ".join(RELAY_BACKENDS))
            continue
        out[name] = TargetConfig(
            name=name, backend=backend, gateway_url=url, api_key=get("API_KEY"), model=model,
            reasoning_effort=get("REASONING_EFFORT"),
            timeout_seconds=_num(get("TIMEOUT_SECONDS"), float, name, "TIMEOUT_SECONDS"),
            concurrency=_num(get("CONCURRENCY"), int, name, "CONCURRENCY"))
    return out


# Process-wide caches: resolution runs per document, so targets are parsed (and their
# warnings logged) once per environment, and each named target's relay is built once.
_TARGETS_CACHE: dict[frozenset, dict[str, TargetConfig]] = {}
_RELAYS: dict[tuple[str, TargetConfig], "Relay | None"] = {}
_REMOTE: dict[frozenset, "Relay | None"] = {}
_WARNED: set[tuple] = set()
_CONCURRENCY: dict[int, int] = {}   # id(relay) -> its target's CONCURRENCY (relays live in _RELAYS)
_DOWN_UNTIL: dict[tuple, float] = {}  # (target, model) -> skip it until this time (fallback cooldown)


def _env_seconds(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name) or default)
    except ValueError:
        return default


def _cutoff_from_env() -> float | None:
    """MODEL_FALLBACK_AFTER_SECONDS: give up on the primary after this long. Empty/0/negative =
    no cutoff (the convention for timeouts here), leaving it to the relay's own timeout."""
    v = _env_seconds("MODEL_FALLBACK_AFTER_SECONDS", 0.0)
    return v if v > 0 else None


FALLBACK_AFTER_SECONDS = _cutoff_from_env()
FALLBACK_COOLDOWN_SECONDS = _env_seconds("MODEL_FALLBACK_COOLDOWN_SECONDS", 300.0)


def _now() -> float:
    return time.monotonic()


def _is_outage(e: BaseException) -> bool:
    """A failure that says the target is down (worth skipping it for a while), as opposed to a
    problem with this request. Duck-typed so this module needs no HTTP library: httpx and the
    Anthropic SDK both expose `.response.status_code` or `.status_code`."""
    if isinstance(e, (asyncio.TimeoutError, TimeoutError, ConnectionError)):
        return True
    name = type(e).__name__
    if any(k in name for k in ("Timeout", "Connect", "Network", "RemoteProtocol", "ReadError", "Transport")):
        return True
    status = getattr(getattr(e, "response", None), "status_code", None) or getattr(e, "status_code", None)
    return isinstance(status, int) and (status == 429 or status >= 500)


def _empty(resp) -> bool:
    if resp is None:
        return True
    if isinstance(resp, (dict, list, str)):
        return not resp
    text = getattr(resp, "text", None)
    return isinstance(text, str) and not text.strip()


def cached_targets(env: Mapping[str, str]) -> dict[str, TargetConfig]:
    """load_targets, memoized on the MODEL_TARGET* part of the environment."""
    key = frozenset((k, v) for k, v in env.items() if k.startswith("MODEL_TARGET"))
    if key not in _TARGETS_CACHE:
        _TARGETS_CACHE[key] = load_targets(env)
    return _TARGETS_CACHE[key]


def cached_remote_relay(env: Mapping[str, str], settings):
    """The built-in `remote` target: a relay from the SUMMARIZATION_* environment, built once
    per process (None if SUMMARIZATION_BACKEND is unset or unbuildable). The worker and the
    orchestrator both use it, so `remote` means the same thing on every path."""
    key = frozenset((k, v) for k, v in env.items() if k.startswith("SUMMARIZATION_"))
    if key not in _REMOTE:
        backend = (env.get("SUMMARIZATION_BACKEND") or "").strip()
        relay = None
        if backend:
            try:
                relay = Relay(
                    backend=backend, gateway_url=(env.get("SUMMARIZATION_GATEWAY_URL") or "").strip(),
                    gateway_api_key=(env.get("SUMMARIZATION_GATEWAY_API_KEY") or "").strip(),
                    ollama_url=settings.ollama_url,
                    reasoning_effort=(env.get("SUMMARIZATION_REASONING_EFFORT") or "").strip() or None,
                    timeout=(env.get("SUMMARIZATION_TIMEOUT_SECONDS") or "").strip() or None,
                    ollama_num_ctx=settings.ollama_num_ctx, ollama_keep_alive=settings.ollama_keep_alive)
            except Exception as e:  # noqa: BLE001 - a bad remote must not break ingestion
                logger.warning("the 'remote' target (SUMMARIZATION_*) could not be built (%s)", e)
        _REMOTE[key] = relay
    return _REMOTE[key]


def _warn_once(key: tuple, msg: str, *args) -> None:
    """Fallback warnings repeat per document otherwise; say each one once per process."""
    if key not in _WARNED:
        _WARNED.add(key)
        logger.warning(msg, *args)


def reset_caches() -> None:
    """For tests: forget parsed targets, built relays and warnings already given."""
    _TARGETS_CACHE.clear()
    _RELAYS.clear()
    _REMOTE.clear()
    _WARNED.clear()
    _CONCURRENCY.clear()
    _DOWN_UNTIL.clear()


def relay_concurrency(relay) -> int:
    """The CONCURRENCY of the named target this relay was built for, or 0 if it has none
    (the local and remote relays, or a target that doesn't set it). Behind a fallback it is the
    primary's, except while the primary is in cooldown: then the fallback's (16 at once is for
    aibox2, not for the local Ollama standing in for it)."""
    if isinstance(relay, FallbackRelay):
        relay = relay.fallback if relay.down() else relay.primary
    return _CONCURRENCY.get(id(relay), 0)


class FallbackRelay:
    """A target's relay with a fallback. A call goes to the primary unless that target + model
    is in cooldown. If the primary fails or answers with nothing, the same call runs on the
    fallback relay with the fallback model; an outage-type failure (see _is_outage) also puts
    the target + model in cooldown for FALLBACK_COOLDOWN_SECONDS, process-wide."""

    def __init__(self, primary, fallback, fallback_model: str, *, name: str, fallback_name: str,
                 model: str = ""):
        self.primary, self.fallback, self.fallback_model = primary, fallback, fallback_model
        self.name, self.fallback_name, self.model = name, fallback_name, model

    def _key(self, kw: dict) -> tuple:
        return (self.name, kw.get("model") or self.model)

    def down(self, kw: dict | None = None) -> bool:
        return _DOWN_UNTIL.get(self._key(kw or {}), 0) > _now()

    def _failed(self, kw: dict, reason: str, outage: bool) -> None:
        key = self._key(kw)
        if outage:
            if key not in _DOWN_UNTIL or _DOWN_UNTIL[key] <= _now():
                logger.warning("model target %r (%s) failed (%s); using fallback %r (%s) for %.0fs",
                               self.name, key[1], reason, self.fallback_name, self.fallback_model,
                               FALLBACK_COOLDOWN_SECONDS)
            _DOWN_UNTIL[key] = _now() + FALLBACK_COOLDOWN_SECONDS
        else:
            logger.warning("model target %r (%s): %s; this call uses fallback %r", self.name, key[1],
                           reason, self.fallback_name)

    def _ok(self, kw: dict) -> None:
        if _DOWN_UNTIL.pop(self._key(kw), None) is not None:
            logger.warning("model target %r (%s) answers again; leaving fallback %r",
                           self.name, self._key(kw)[1], self.fallback_name)

    @staticmethod
    def _reason(e: BaseException) -> str:
        if isinstance(e, asyncio.TimeoutError) and FALLBACK_AFTER_SECONDS and not str(e):
            return f"no answer in {FALLBACK_AFTER_SECONDS:.0f}s"
        return f"{type(e).__name__}: {str(e)[:200]}"

    async def _call(self, method: str, kw: dict):
        if not self.down(kw):
            try:
                coro = getattr(self.primary, method)(**kw)
                resp = await (asyncio.wait_for(coro, FALLBACK_AFTER_SECONDS) if FALLBACK_AFTER_SECONDS
                              else coro)
                if not _empty(resp):
                    self._ok(kw)
                    return resp
                self._failed(kw, "an empty answer", outage=False)
            except Exception as e:  # noqa: BLE001 - any primary failure is what the fallback is for
                self._failed(kw, self._reason(e), outage=_is_outage(e))
        return await getattr(self.fallback, method)(**{**kw, "model": self.fallback_model})

    async def complete(self, **kw):
        return await self._call("complete", kw)

    async def complete_structured(self, **kw):
        return await self._call("complete_structured", kw)

    def complete_sync(self, **kw):
        """codesum / tracksum summarize synchronously; same rules, the relay's own timeout."""
        if not self.down(kw):
            try:
                resp = self.primary.complete_sync(**kw)
                if not _empty(resp):
                    self._ok(kw)
                    return resp
                self._failed(kw, "an empty answer", outage=False)
            except Exception as e:  # noqa: BLE001
                self._failed(kw, self._reason(e), outage=_is_outage(e))
        return self.fallback.complete_sync(**{**kw, "model": self.fallback_model})

    def __getattr__(self, name):
        return getattr(self.primary, name)


def registry_entry(registry_path: str, workspace_id: str) -> dict | None:
    """The workspace's registry entry, or None if the registry is missing, corrupt or lacks it."""
    try:
        with open(registry_path) as fh:
            registry = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(registry, list):
        return None
    for entry in registry:
        if isinstance(entry, dict) and entry.get("id") == workspace_id:
            return entry
    return None


def choose(entry: dict | None, role: str) -> tuple[str, str | None]:
    """(target name, explicit model or None) for one role of one noosphere."""
    entry = entry or {}
    target = entry.get(f"{role}_target") or entry.get("model_target") or "local"
    model = entry.get(f"{role}_model")
    return (str(target).strip().lower() or "local",
            model if isinstance(model, str) and model.strip() else None)


class ModelRouter:
    """Turns a noosphere's choice into (relay, model). Builds each named target's relay once."""

    def __init__(self, settings, *, local_relay, summ_relay=None,
                 targets: dict[str, TargetConfig] | None = None):
        self.settings = settings
        self.local_relay = local_relay
        self.summ_relay = summ_relay
        self.targets = targets or {}

    def _default_model(self, role: str) -> str:
        return getattr(self.settings, f"{role}_model", "") or getattr(self.settings, "classification_model", "")

    def _relay_for(self, name: str):
        t = self.targets[name]
        key = (name, t)
        if key not in _RELAYS:
            try:
                _RELAYS[key] = Relay(
                    backend=t.backend, gateway_url=t.gateway_url, gateway_api_key=t.api_key,
                    # The relay ignores gateway_url for ollama: an ollama target's URL is its Ollama.
                    ollama_url=t.gateway_url if t.backend == "ollama" else self.settings.ollama_url,
                    reasoning_effort=t.reasoning_effort or None,
                    timeout=t.timeout_seconds or None, ollama_num_ctx=self.settings.ollama_num_ctx,
                    ollama_keep_alive=self.settings.ollama_keep_alive)
                if t.concurrency > 0:
                    _CONCURRENCY[id(_RELAYS[key])] = t.concurrency
            except Exception as e:  # noqa: BLE001 - a bad target must not break ingestion
                logger.warning("model target %r: could not build its relay (%s); its noospheres run locally",
                               name, e)
                _RELAYS[key] = None
        return _RELAYS[key]

    def resolve(self, role: str, entry: dict | None, workspace: str = "") -> tuple:
        relay, model, target = self._resolve(role, entry, workspace)
        fb = str((entry or {}).get("fallback_target") or "").strip().lower()
        if not fb or fb == target or relay is self.local_relay and fb == "local":
            return relay, model
        fb_model = (entry or {}).get("fallback_model")
        fb_relay, fb_default, _ = self._resolve(role, {"model_target": fb}, workspace)
        if fb_relay is relay or fb_relay is None or (fb != "local" and fb_relay is self.local_relay):
            return relay, model             # the fallback isn't available: just the primary
        fb_model = fb_model.strip() if isinstance(fb_model, str) and fb_model.strip() else fb_default
        return FallbackRelay(relay, fb_relay, fb_model, name=target, fallback_name=fb, model=model), model

    def _resolve(self, role: str, entry: dict | None, workspace: str = "") -> tuple:
        relay, model = self._resolve_one(role, entry, workspace)
        return relay, model, choose(entry, role)[0]

    def _resolve_one(self, role: str, entry: dict | None, workspace: str = "") -> tuple:
        target, model = choose(entry, role)
        default = self._default_model(role)
        if target == "local":
            return self.local_relay, model or default
        if target == "remote":
            if self.summ_relay is not None:
                return self.summ_relay, model or default
            _warn_once(("remote", workspace, role), "workspace %s wants %s on 'remote' but no "
                       "SUMMARIZATION_BACKEND relay is configured; running locally", workspace, role)
            return self.local_relay, default
        if target not in self.targets:
            _warn_once(("unknown", workspace, role, target), "workspace %s names model target %r for %s, "
                       "which isn't configured; running locally", workspace, target, role)
            return self.local_relay, default
        relay = self._relay_for(target)
        if relay is None:
            return self.local_relay, default
        return relay, model or self.targets[target].model or default
