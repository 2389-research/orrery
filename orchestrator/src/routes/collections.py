# ABOUTME: POST /collections/import — a generic way for a flow OUTSIDE Orrery to write a
# ABOUTME: structured collection (roles + parents + metadata) over HTTP (#137).
"""Two-phase like the /ingest/* routes: this validates the tree, gets-or-creates the
collection, and enqueues an `import_collection` worker job carrying the documents. The
worker writes each one through `upsert_document` (the one per-document write primitive),
so re-importing a key updates it in place and the normal classify/extract pipeline runs.

The route does no model work. Separating imported documents from the rest of the graph is
a read-side concern: slice by ?collection= / ?silo= / ?kind=.
"""
import sqlite3
import uuid

from fastapi import APIRouter, Depends, HTTPException, status

from ..dependencies import require_writable, AuthStore
from ..models import CollectionImportRequest

router = APIRouter()


@router.post("/collections/import", status_code=status.HTTP_202_ACCEPTED)
async def import_collection(request: CollectionImportRequest,
                            auth: AuthStore = Depends(require_writable)):
    store = auth.store
    try:
        existing = store.collections.get_by_path(request.path)
        if existing is None:
            collection_id = str(uuid.uuid4())
            try:
                store.collections.create(collection_id, request.name, request.path,
                                         request.path, kind=request.kind,
                                         provenance_kind=request.provenance_kind)
            except sqlite3.IntegrityError:
                # A concurrent import won the UNIQUE(path) race; reuse its collection.
                existing = store.collections.get_by_path(request.path)
                if existing is None:
                    raise
        if existing is not None:
            # Never write into a collection some other flow owns (a repo, a meridian
            # collection): its documents would be re-parented or, with replace, deleted.
            if existing["kind"] != request.kind:
                raise HTTPException(
                    status_code=409,
                    detail=f"collection path {request.path!r} belongs to a "
                           f"{existing['kind']!r} collection, not {request.kind!r}")
            collection_id = existing["id"]
            # The importer owns this collection: a re-import may rename it or re-classify
            # its silo. A provenance change takes effect on the next co-occurrence pass.
            store.conn.execute(
                "UPDATE collections SET name = ?, provenance_kind = COALESCE(?, provenance_kind) "
                "WHERE id = ?", (request.name, request.provenance_kind, collection_id))
            store.conn.commit()

        job_id = str(uuid.uuid4())
        store.jobs.create(job_id, "import_collection", collection_id, {
            "collection_id": collection_id,
            "path": request.path,
            "replace": request.replace,
            "domain_path": request.domain_path,
            "documents": [d.model_dump() for d in request.documents],
        })
    finally:
        store.close()

    return {"job_id": job_id, "collection_id": collection_id}
