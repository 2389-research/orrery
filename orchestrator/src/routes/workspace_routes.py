"""Workspace CRUD endpoints.

Manages workspaces as separate .db files via a JSON registry.
"""

import os
import json
import uuid
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel

from ..auth import AuthUser, require_role
from ..dependencies import require_writable
from ..models import SetModelsRequest, SetSummarizationRequest

router = APIRouter()


# --- SQLite workspace registry ---

def _registry_path(create: bool = True) -> str:
    from ..config import get_settings
    base_dir = os.path.dirname(get_settings().db_path)
    ws_dir = os.path.join(base_dir, "workspaces")
    if create:
        os.makedirs(ws_dir, exist_ok=True)
    return os.path.join(ws_dir, "registry.json")

def _load_registry() -> list[dict]:
    path = _registry_path()
    if not os.path.exists(path):
        default = [{"id": "default", "name": "Default", "description": "", "status": "active",
                     "createdAt": datetime.now(timezone.utc).isoformat()}]
        _save_registry(default)
        return default
    with open(path) as f:
        return json.load(f)

def _save_registry(workspaces: list[dict]):
    import tempfile
    path = _registry_path()
    # Atomic write — write to temp file then rename
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(workspaces, f, indent=2)
        os.replace(tmp, path)
    except Exception:
        os.unlink(tmp)
        raise


# --- Models ---

class CreateWorkspaceRequest(BaseModel):
    name: str
    description: str = ""

class RenameWorkspaceRequest(BaseModel):
    name: str

class CreateViewRequest(BaseModel):
    name: str
    parent: str
    slice: dict


# --- Endpoints ---

@router.post("/workspaces", status_code=status.HTTP_201_CREATED)
async def create_workspace(
    req: CreateWorkspaceRequest,
    response: Response,
    user: AuthUser = Depends(require_role("admin")),
):
    ws_id = str(uuid.uuid4())[:8]
    # Create the workspace DB before recording it in the registry so a failed
    # init_db doesn't leave behind a registry entry pointing at nothing.
    from ..db import init_db
    from ..repositories.factory import _sqlite_workspace_db_path
    init_db(_sqlite_workspace_db_path(ws_id))
    registry = _load_registry()
    registry.append({
        "id": ws_id, "name": req.name, "description": req.description,
        "status": "active", "createdAt": datetime.now(timezone.utc).isoformat(),
    })
    _save_registry(registry)
    response.headers["Location"] = f"/workspaces/{ws_id}"
    return {"workspaceId": ws_id, "name": req.name}


@router.post("/views")
async def create_view(
    req: CreateViewRequest,
    user: AuthUser = Depends(require_role("editor")),
):
    """Create a read-only virtual noosphere: a slice (facet view) of a parent workspace (#119)."""
    from ..pipeline.slice import parse_slice
    from ..pipeline.time_scope import TimeScopeError
    registry = _load_registry()
    parent = next((w for w in registry
                   if w["id"] == req.parent and w.get("status") != "archived"), None)
    if parent is None:
        raise HTTPException(404, "Parent workspace not found")
    if parent.get("kind") == "virtual":
        raise HTTPException(400, "A view cannot be sliced from another view")
    try:
        parsed = parse_slice(req.slice)
    except TimeScopeError as e:
        raise HTTPException(400, str(e))
    except (TypeError, ValueError, AttributeError) as e:
        raise HTTPException(400, f"malformed slice: {e}")
    if parsed is None:
        raise HTTPException(400, "slice has no facets")
    view_id = uuid.uuid4().hex
    registry.append({
        "id": view_id, "name": req.name, "kind": "virtual", "parent": req.parent,
        "slice": req.slice, "status": "active",
        "createdAt": datetime.now(timezone.utc).isoformat(),
    })
    _save_registry(registry)
    return {"id": view_id, "name": req.name}


@router.get("/workspaces")
async def list_workspaces(user: AuthUser = Depends(require_role("viewer"))):
    """Return all active workspaces."""
    registry = _load_registry()
    return [ws for ws in registry if ws.get("status") != "archived"]


@router.patch("/workspaces/{workspace_id}")
async def rename_workspace(
    workspace_id: str,
    req: RenameWorkspaceRequest,
    user: AuthUser = Depends(require_role("admin")),
):
    registry = _load_registry()
    for ws in registry:
        if ws["id"] == workspace_id:
            ws["name"] = req.name
            _save_registry(registry)
            return {"updated": True}
    raise HTTPException(404, "Workspace not found")


@router.delete("/workspaces/{workspace_id}")
async def archive_workspace(
    workspace_id: str,
    user: AuthUser = Depends(require_role("admin")),
):
    """Soft delete — sets status to archived."""
    registry = _load_registry()
    for ws in registry:
        if ws["id"] == workspace_id:
            ws["status"] = "archived"
            _save_registry(registry)
            return {"archived": True}
    raise HTTPException(404, "Workspace not found")


def _set_summarization(workspace_id: str, target: str, model: str | None) -> dict | None:
    """Set the per-workspace summarization override the worker reads from the registry.
    A null model clears it so the global default applies. None if workspace unknown."""
    registry = _load_registry()
    for ws in registry:
        if ws["id"] == workspace_id:
            ws["summarization_target"] = target
            if model:
                ws["summarization_model"] = model
            else:
                ws.pop("summarization_model", None)
            _save_registry(registry)
            return {"summarization_target": ws["summarization_target"],
                    "summarization_model": ws.get("summarization_model")}
    return None


@router.put("/workspaces/{workspace_id}/summarization",
            dependencies=[Depends(require_writable)])
async def set_workspace_summarization(
    workspace_id: str,
    req: SetSummarizationRequest,
    user: AuthUser = Depends(require_role("admin")),
):
    if req.target not in ("local", "remote"):
        raise HTTPException(400, "target must be 'local' or 'remote'")
    result = _set_summarization(workspace_id, req.target, req.model)
    if result is None:
        raise HTTPException(404, "Workspace not found")
    return result


_MODEL_FIELDS = ("model_target", "summarization_target", "summarization_model", "classification_target",
                 "classification_model", "extraction_target", "extraction_model", "fallback_target",
                 "fallback_model")


@router.put("/workspaces/{workspace_id}/models", dependencies=[Depends(require_writable)])
async def set_workspace_models(
    workspace_id: str,
    req: SetModelsRequest,
    user: AuthUser = Depends(require_role("admin")),
):
    """Choose where this workspace's summaries, classification and extraction run: `local`,
    `remote`, or a named target from MODEL_TARGETS. Only names and models are stored here;
    targets' URLs and keys stay in the environment. A role target of "" clears that role's
    override (it inherits `model_target` again); `model_target: ""` clears the shorthand."""
    from ..pipeline.model_targets import choose, load_targets
    allowed = {"local", "remote"} | set(load_targets(os.environ))
    shorthand = req.model_target.strip().lower() if req.model_target is not None else None
    fallback = req.fallback_target.strip().lower() if req.fallback_target is not None else None
    roles = {}
    for role in ("summarization", "classification", "extraction"):
        c = getattr(req, role)
        if c is not None:
            roles[role] = (c.target.strip().lower(), (c.model or "").strip() or None)
    bad = sorted({t for t in ([shorthand] if shorthand else []) + ([fallback] if fallback else [])
                  + [t for t, _ in roles.values() if t]
                  if t not in allowed})
    if bad:
        raise HTTPException(400, f"unknown model target(s) {bad}; configured: {sorted(allowed)}")
    registry = _load_registry()
    for ws in registry:
        if ws["id"] != workspace_id:
            continue
        updated = dict(ws)
        if shorthand is not None:
            if shorthand:
                updated["model_target"] = shorthand
            else:
                updated.pop("model_target", None)
        if fallback is not None:
            if fallback:
                updated["fallback_target"] = fallback
            else:
                updated.pop("fallback_target", None)
                updated.pop("fallback_model", None)
        if req.fallback_model is not None and fallback != "":
            if req.fallback_model.strip():
                updated["fallback_model"] = req.fallback_model.strip()
            else:
                updated.pop("fallback_model", None)
        for role, (target, model) in roles.items():
            if not target:                      # inherit again
                updated.pop(f"{role}_target", None)
                updated.pop(f"{role}_model", None)
                continue
            updated[f"{role}_target"] = target
            if model:
                updated[f"{role}_model"] = model
            else:
                updated.pop(f"{role}_model", None)
        if updated.get("fallback_model") and not updated.get("fallback_target"):
            raise HTTPException(400, "fallback_model needs a fallback_target (it is the model used there)")
        # `remote` has no default model for these roles: the global (local) model names would
        # be sent to the remote relay and every job would fail. Require an explicit model.
        needs = [r for r in ("classification", "extraction") if choose(updated, r) == ("remote", None)]
        if needs:
            raise HTTPException(400, f"'remote' needs an explicit model for {needs}; set e.g. "
                                     f'{{"{needs[0]}": {{"target": "remote", "model": "<model>"}}}}')
        ws.clear()
        ws.update(updated)
        _save_registry(registry)
        return {k: ws.get(k) for k in _MODEL_FIELDS}
    raise HTTPException(404, "Workspace not found")
