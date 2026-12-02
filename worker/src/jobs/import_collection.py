# ABOUTME: import_collection job (#137) — writes a structured collection built OUTSIDE Orrery,
# ABOUTME: one upsert_document per document, keyed <collection path>/<key>; optional replace.
"""Phase 2 of POST /collections/import. The route validated the tree and created the
collection; this writes each document through `upsert_document`, so an import gets exactly
what every other flow gets: update-in-place by source_path + content hash, classification
(or a fixed domain), extraction, and the co-occurrence projection.

A parent is stored as the parent's source_path, which /collections/{id}/structure matches
against a group's source_path (imported titles are free text, so a title can't be a key).
"""
import json

from orrery_relay import Relay

from ..config import get_settings
from ..db import get_connection, recompute_cooccurrence
from .scan_source import _soft_delete_document
from .upsert_document import upsert_document, _recount_collection


def _foreign(conn, collection_id: str, source_path: str) -> bool:
    """True when an active document already sits at source_path but is not a member of
    this collection. upsert_document would adopt it and rewrite its membership, pulling
    it out of whatever collection it belongs to; an import must never do that."""
    row = conn.execute(
        "SELECT d.id, EXISTS(SELECT 1 FROM document_collections dc WHERE dc.document_id = d.id "
        "AND dc.collection_id = ?) AS mine FROM documents d "
        "WHERE d.source_path = ? AND d.invalid_at IS NULL", (collection_id, source_path)).fetchone()
    return row is not None and not row["mine"]


def _sync_membership(conn, doc_id, collection_id, parent_path, role, emits) -> None:
    """upsert_document skips an unchanged body entirely, membership included, so a re-import
    that only moves a document in the tree (new parent / role / emits) would be lost. Write
    the membership every time; if the emits gate flipped, re-project the doc's edges."""
    old = conn.execute(
        "SELECT emits_cooccurrence FROM document_collections WHERE document_id = ? AND collection_id = ?",
        (doc_id, collection_id)).fetchone()
    conn.execute(
        "INSERT OR REPLACE INTO document_collections "
        "(document_id, collection_id, parent_path, role, emits_cooccurrence) VALUES (?, ?, ?, ?, ?)",
        (doc_id, collection_id, parent_path, role, int(emits)))
    if old is not None and int(old["emits_cooccurrence"] or 0) != int(emits):
        ents = [r[0] for r in conn.execute(
            "SELECT DISTINCT entity_id FROM entity_sources WHERE document_id = ?", (doc_id,))]
        if ents:
            recompute_cooccurrence(conn, ents)


async def import_collection(conn, relay, settings, config: dict) -> dict:
    collection_id = config["collection_id"]
    base = config["path"].rstrip("/")
    domain_path = config.get("domain_path")

    def sp(key):
        return f"{base}/{key}"

    seen: set[str] = set()
    actions = {"created": 0, "updated": 0, "skipped": 0, "conflict": 0}
    for d in config["documents"]:
        source_path = sp(d["key"])
        seen.add(source_path)
        if _foreign(conn, collection_id, source_path):
            actions["conflict"] += 1
            continue
        role = d.get("role") or "leaf"
        emits = d.get("emits_cooccurrence")
        if emits is None:
            emits = role == "leaf"
        parent_path = sp(d["parent"]) if d.get("parent") else None
        res = await upsert_document(
            conn, relay, settings, source_path=source_path, title=d["title"],
            content=d["content"], collection_id=collection_id, role=role,
            parent_path=parent_path, content_type=d.get("content_type") or "text",
            metadata=d.get("metadata"), domain_path=domain_path,
            classify=domain_path is None, emits_cooccurrence=emits)
        actions[res["action"]] = actions.get(res["action"], 0) + 1
        if res["action"] == "skipped":
            _sync_membership(conn, res["document_id"], collection_id, parent_path, role, emits)
            conn.commit()

    deleted = 0
    if config.get("replace"):
        # Only documents this import path owns: members of the collection under <path>/.
        for row in conn.execute(
                "SELECT d.id, d.source_path FROM documents d "
                "JOIN document_collections dc ON dc.document_id = d.id AND dc.collection_id = ? "
                "WHERE d.invalid_at IS NULL AND d.source_path LIKE ? ESCAPE '\\'",
                (collection_id, base.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "/%")
        ).fetchall():
            if row["source_path"] not in seen:
                _soft_delete_document(conn, row["id"])
                deleted += 1

    _recount_collection(conn, collection_id)
    conn.commit()
    return {"actions": actions, "deleted": deleted}


async def run_import_collection(job: dict, db_path: str) -> None:
    settings = get_settings()
    relay = Relay.from_settings(settings)
    config = json.loads(job["config"]) if job["config"] else {}
    conn = get_connection(db_path)
    try:
        res = await import_collection(conn, relay, settings, config)
        print(f"[import_collection] {config.get('path')}: {res}", flush=True)
    finally:
        conn.close()
