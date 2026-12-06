# ABOUTME: Orchestrator-side resolver: (relay, model) for a workspace's classification or
# ABOUTME: extraction on upload/reclassify, from its registry entry and model_targets.py.

import os


def resolve_model_for_workspace(role: str, settings, workspace_id: str | None, *, local_relay):
    """(relay, model) for `role` in `workspace_id`. No workspace, or no registry entry, means
    today's defaults. `remote` is the shared SUMMARIZATION_* relay, the same one the worker
    uses, so uploads and worker ingest classify a noosphere the same way."""
    from ..routes.workspace_routes import _registry_path
    from .model_targets import ModelRouter, cached_remote_relay, cached_targets, registry_entry
    entry = registry_entry(_registry_path(create=False), workspace_id) if workspace_id else None
    router = ModelRouter(settings, local_relay=local_relay, summ_relay=cached_remote_relay(os.environ, settings),
                         targets=cached_targets(os.environ))
    return router.resolve(role, entry, workspace=workspace_id or "")
