# ABOUTME: Worker-side resolver: which (relay, model) a workspace's summaries, classification or
# ABOUTME: extraction use, from its registry entry and the named model targets (model_targets.py).

import os
from pathlib import Path

from .model_targets import ModelRouter, cached_remote_relay, cached_targets, registry_entry


def db_path_of(conn) -> str:
    """The main database file of a connection (for callers that hold a connection, not a path)."""
    return conn.execute("PRAGMA database_list").fetchone()[2]


def resolve_model(role: str, settings, db_path: str, *, local_relay, summ_relay=None, env=None):
    """(relay, model) for `role` in the workspace whose DB is `db_path`. The registry sits at
    <dir of settings.db_path>/workspaces/registry.json and the workspace id is the DB's folder,
    as for the summarization route. Unknown or broken targets run locally (with a warning)."""
    registry = os.path.join(os.path.dirname(settings.db_path), "workspaces", "registry.json")
    ws_id = Path(db_path).parent.name
    env = os.environ if env is None else env
    if summ_relay is None:   # the shared per-process `remote` relay (built once, not per document)
        summ_relay = cached_remote_relay(env, settings)
    router = ModelRouter(settings, local_relay=local_relay, summ_relay=summ_relay,
                         targets=cached_targets(env))
    return router.resolve(role, registry_entry(registry, ws_id), workspace=ws_id)
