# ABOUTME: Named model targets (local, remote, MODEL_TARGETS=...) and each noosphere's choice of
# ABOUTME: target + model for summaries, classification and extraction. Mirrored in the orchestrator.

"""Where a noosphere's model work runs.

Targets are global config (URLs and keys never live in the registry):

- ``local``: the main relay and the global models (today's behaviour)
- ``remote``: the SUMMARIZATION_* relay (today's per-noosphere "remote")
- named targets from ``MODEL_TARGETS=aibox2,...`` with ``MODEL_TARGET_<N>_BACKEND``,
  ``_GATEWAY_URL``, ``_API_KEY``, ``_MODEL`` and optional ``_REASONING_EFFORT``,
  ``_TIMEOUT_SECONDS``, ``_CONCURRENCY``

A noosphere's registry entry picks one per role: the role's own field
(``summarization_target`` / ``classification_target`` / ``extraction_target``), else the
``model_target`` shorthand, else ``local``. The model is the role's ``*_model``, else the
target's ``_MODEL``, else the global one. An unknown or unbuildable target runs locally with a
warning: model work is never dropped because of a config mistake.

Stdlib + orrery_relay only, so the orchestrator can carry a byte-identical copy.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Mapping

from orrery_relay import Relay

logger = logging.getLogger("model_targets")

ROLES: tuple[str, ...] = ("summarization", "classification", "extraction")
RESERVED = {"local", "remote"}


@dataclass(frozen=True)
class TargetConfig:
    name: str
    backend: str
    gateway_url: str
    api_key: str
    model: str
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
    """Named targets from the environment. A target missing its backend or URL is skipped
    (with a warning), so a half-written config can't route work into a dead end."""
    out: dict[str, TargetConfig] = {}
    for raw in (env.get("MODEL_TARGETS") or "").split(","):
        name = raw.strip().lower()
        if not name:
            continue
        if name in RESERVED:
            logger.warning("MODEL_TARGETS names %r, which is built in; ignoring it", name)
            continue
        get = lambda f: (env.get(_env_key(name, f)) or "").strip()  # noqa: E731
        backend, url = get("BACKEND"), get("GATEWAY_URL")
        if not backend or not url:
            logger.warning("model target %r is missing %s; it is not available", name,
                           " and ".join(k for k, v in (("BACKEND", backend), ("GATEWAY_URL", url)) if not v))
            continue
        out[name] = TargetConfig(
            name=name, backend=backend, gateway_url=url, api_key=get("API_KEY"), model=get("MODEL"),
            reasoning_effort=get("REASONING_EFFORT"),
            timeout_seconds=_num(get("TIMEOUT_SECONDS"), float, name, "TIMEOUT_SECONDS"),
            concurrency=_num(get("CONCURRENCY"), int, name, "CONCURRENCY"))
    return out


# Process-wide caches: resolution runs per document, so targets are parsed (and their
# warnings logged) once per environment, and each named target's relay is built once.
_TARGETS_CACHE: dict[frozenset, dict[str, TargetConfig]] = {}
_RELAYS: dict[tuple[str, TargetConfig], "Relay | None"] = {}


def cached_targets(env: Mapping[str, str]) -> dict[str, TargetConfig]:
    """load_targets, memoized on the MODEL_TARGET* part of the environment."""
    key = frozenset((k, v) for k, v in env.items() if k.startswith("MODEL_TARGET"))
    if key not in _TARGETS_CACHE:
        _TARGETS_CACHE[key] = load_targets(env)
    return _TARGETS_CACHE[key]


def reset_caches() -> None:
    """For tests: forget parsed targets and built relays."""
    _TARGETS_CACHE.clear()
    _RELAYS.clear()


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
                    ollama_url=self.settings.ollama_url, reasoning_effort=t.reasoning_effort or None,
                    timeout=t.timeout_seconds or None, ollama_num_ctx=self.settings.ollama_num_ctx,
                    ollama_keep_alive=self.settings.ollama_keep_alive)
            except Exception as e:  # noqa: BLE001 - a bad target must not break ingestion
                logger.warning("model target %r: could not build its relay (%s); its noospheres run locally",
                               name, e)
                _RELAYS[key] = None
        return _RELAYS[key]

    def resolve(self, role: str, entry: dict | None, workspace: str = "") -> tuple:
        target, model = choose(entry, role)
        default = self._default_model(role)
        if target == "local":
            return self.local_relay, model or default
        if target == "remote":
            if self.summ_relay is not None:
                return self.summ_relay, model or default
            logger.warning("workspace %s wants %s on 'remote' but no SUMMARIZATION_BACKEND relay is "
                           "configured; running locally", workspace, role)
            return self.local_relay, default
        if target not in self.targets:
            logger.warning("workspace %s names model target %r for %s, which isn't configured; "
                           "running locally", workspace, target, role)
            return self.local_relay, default
        relay = self._relay_for(target)
        if relay is None:
            return self.local_relay, default
        return relay, model or self.targets[target].model or default
