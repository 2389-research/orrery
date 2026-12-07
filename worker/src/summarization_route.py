# ABOUTME: Per-workspace decision: summarize on the local relay or the remote (LunaRoute) one.
# ABOUTME: Reads summarization_target/summarization_model from workspaces/registry.json; fails silent to local.
# (resolve_summarization delegates to model_route.resolve_model; see model_targets.py.)

import json
import logging
import os
from pathlib import Path

logger = logging.getLogger("summarization_route")

_DEFAULT = {"target": "local", "model": None}


def workspace_summarization_config(base_db_path: str, db_path: str) -> dict:
    path = os.path.join(os.path.dirname(base_db_path), "workspaces", "registry.json")
    try:
        with open(path) as f:
            registry = json.load(f)
    except (OSError, ValueError):
        return dict(_DEFAULT)
    if not isinstance(registry, list):
        return dict(_DEFAULT)
    ws_id = Path(db_path).parent.name
    for entry in registry:
        if isinstance(entry, dict) and entry.get("id") == ws_id:
            model = entry.get("summarization_model")
            return {
                "target": entry.get("summarization_target") or "local",
                "model": model if isinstance(model, str) and model else None,
            }
    return dict(_DEFAULT)


def resolve_summarization(settings, db_path: str, *, local_relay, summ_relay):
    """Summarization's (relay, model) for a workspace. Kept for existing callers: it is now
    resolve_model("summarization", ...), so it also honours the model_target shorthand and
    named targets (model_targets.py), with unchanged behaviour for local/remote."""
    from .model_route import resolve_model
    if summ_relay is None and workspace_summarization_config(settings.db_path, db_path)["target"] == "remote":
        # Same warning, from the same logger, as before named targets existed (operators'
        # log filters and test_summarization_route pin it).
        logger.warning(
            "workspace %s wants remote summarization but no summarization relay is "
            "configured; falling back to local on %s",
            Path(db_path).parent.name, settings.summarization_model)
        return local_relay, settings.summarization_model
    return resolve_model("summarization", settings, db_path, local_relay=local_relay, summ_relay=summ_relay)
