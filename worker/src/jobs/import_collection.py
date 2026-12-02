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
    """True when an active document already sits at source_path and is not exclusively a
    member of this collection. On a content change upsert_document drops EVERY membership
    of the doc before writing this one, so a doc that is outside this collection, or also
    in another, would be pulled out of that other collection; an import must never do that."""
    row = conn.execute(
        "SELECT EXISTS(SELECT 1 FROM document_collections dc WHERE dc.document_id = d.id "
        "AND dc.collection_id = ?) AS mine, "
        "EXISTS(SELECT 1 FROM document_collections dc WHERE dc.document_id = d.id "
        "AND dc.collection_id != ?) AS shared FROM documents d "
        "WHERE d.source_path = ? AND d.invalid_at IS NULL",
        (collection_id, collection_id, source_path)).fetchone()
    return row is not None and (not row["mine"] or bool(row["shared"]))


def _sync_unchanged(conn, doc_id, collection_id, parent_path, role, emits, content_type) -> None:
    """upsert_document skips an unchanged body (persisting only title + metadata), so a
    re-import that only moves a document in the tree (parent / role / emits) or retypes it
    would be lost. Write those every time; if the emits gate flipped, re-project edges."""
    conn.execute("UPDATE documents SET content_type = ? WHERE id = ?", (content_type, doc_id))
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
    conflicts: list[str] = []
    for d in config["documents"]:
        source_path = sp(d["key"])
        seen.add(source_path)
        if _foreign(conn, collection_id, source_path):
            actions["conflict"] += 1
            conflicts.append(d["key"])
            continue
        role = d.get("role") or "leaf"
        emits = d.get("emits_cooccurrence")
        if emits is None:
            emits = role == "leaf"
        parent_path = sp(d["parent"]) if d.get("parent") else None
        content_type = d.get("content_type") or "text"
        res = await upsert_document(
            conn, relay, settings, source_path=source_path, title=d["title"],
            content=d["content"], collection_id=collection_id, role=role,
            parent_path=parent_path, content_type=content_type,
            metadata=d.get("metadata"), domain_path=domain_path,
            classify=not domain_path, emits_cooccurrence=emits)
        actions[res["action"]] = actions.get(res["action"], 0) + 1
        if res["action"] == "skipped":
            _sync_unchanged(conn, res["document_id"], collection_id, parent_path, role, emits,
                            content_type)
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
    return {"actions": actions, "deleted": deleted, "conflicts": conflicts}


async def run_import_collection(job: dict, db_path: str) -> None:
    settings = get_settings()
    relay = Relay.from_settings(settings)
    config = json.loads(job["config"]) if job["config"] else {}
    conn = get_connection(db_path)
    try:
        res = await import_collection(conn, relay, settings, config)
        # The caller only gets a job id, so the per-document outcome (notably which keys were
        # refused as conflicts) goes on the job row, readable via GET /jobs/{id}.
        conn.execute("UPDATE jobs SET result = ? WHERE id = ?", (json.dumps(res), job["id"]))
        conn.commit()
        print(f"[import_collection] {config.get('path')}: {res}", flush=True)
    finally:
        conn.close()
