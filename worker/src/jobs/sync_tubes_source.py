# ABOUTME: The `tubes` watched-source type: each scheduled scan runs one sync_tubes pass over the
# ABOUTME: agent-tubes lake, creating the noosphere's tubes collection and extraction spec once.
"""Register the lake once and the source sweep keeps the noosphere current:

    POST /watched-sources {"type": "tubes", "uri": "https://tubes.2389.dev", "noosphere": "<id>",
                           "cadence_hours": 0.25,
                           "config_json": {"token_file": "/data/secrets/tubes-token",
                                           "aliases": {"<uploader>": "<name>"}}}

The source's config holds the pass options sync_tubes takes (token_file, aliases, floor_hours,
lateness_hours, segmentation, session_limit). The server is the source's uri. On the first scan
this adapter adds what the pass needs and the noosphere may not have yet:

- the noosphere's one `tubes` collection (an existing one is adopted, because sync_tubes allows
  a single lake collection per workspace), remembered in the source config as collection_id;
- a general extraction spec, so each pass queues extraction for the sessions it wrote.

Each pass runs as its own `sync_tubes` job row, so GET /jobs shows its counts.
"""

from __future__ import annotations

import json
import uuid

from .runner import mark_job_completed, mark_job_failed
from .sync_tubes import run_sync_tubes

PASS_OPTIONS = ("token_file", "aliases", "floor_hours", "lateness_hours", "segmentation", "session_limit")

GENERAL_SPEC = ("Extract the named entities in the text: software projects, repositories, tools, services, "
                "files, APIs, people, organisations and concepts. Use a short type label for each.")


def _collection(conn, ws, source_config: dict, source_id: str) -> str:
    cid = source_config.get("collection_id")
    if cid and conn.execute("SELECT 1 FROM collections WHERE id=?", (cid,)).fetchone():
        return cid
    row = conn.execute("SELECT id FROM collections WHERE kind='tubes' LIMIT 1").fetchone()
    if row:
        cid = row[0]
    else:
        cid = str(uuid.uuid4())
        conn.execute(
            "INSERT INTO collections (id, name, path, root_path, kind, provenance_kind, document_count) "
            "VALUES (?, 'Agent sessions', ?, ?, 'tubes', ?, 0)",
            (cid, f"agent-sessions-{source_id[:8]}", ws["uri"], ws["provenance_kind"] or "agent_report"))
    source_config["collection_id"] = cid
    conn.execute("UPDATE watched_sources SET config_json=? WHERE id=?", (json.dumps(source_config), source_id))
    return cid


def _general_spec(conn) -> str:
    row = conn.execute("SELECT id FROM specs WHERE domain_path IS NULL ORDER BY version DESC LIMIT 1").fetchone()
    if row:
        return row[0]
    spec_id = str(uuid.uuid4())
    conn.execute("INSERT INTO specs (id, domain_path, version, spec_content) VALUES (?, NULL, 1, ?)",
                 (spec_id, GENERAL_SPEC))
    return spec_id


def _db_path(conn) -> str:
    return conn.execute("PRAGMA database_list").fetchone()[2]


async def sync_tubes_source(conn, relay, settings, ws, source_config, source_id) -> dict:
    collection_id = _collection(conn, ws, source_config, source_id)
    spec_id = _general_spec(conn)
    config = {k: source_config[k] for k in PASS_OPTIONS if k in source_config}
    config.update(collection_id=collection_id, spec_id=spec_id, server=ws["uri"])
    job_id = str(uuid.uuid4())
    conn.execute("INSERT INTO jobs (id, type, target, status, config, started_at) "
                 "VALUES (?, 'sync_tubes', ?, 'running', ?, CURRENT_TIMESTAMP)",
                 (job_id, collection_id, json.dumps(config)))
    conn.commit()          # the pass opens its own connection; nothing may stay locked here

    try:
        await run_sync_tubes({"id": job_id, "type": "sync_tubes", "target": collection_id,
                              "config": json.dumps(config)}, _db_path(conn))
    except Exception as e:  # noqa: BLE001 - recorded on the pass's job, then re-raised for the source
        conn.rollback()
        mark_job_failed(conn, job_id, str(e))
        raise
    mark_job_completed(conn, job_id)
    row = conn.execute("SELECT result FROM jobs WHERE id=?", (job_id,)).fetchone()
    result = json.loads(row[0]) if row and row[0] else {}
    return {"actions": result.get("sessions") or {}, "deleted": 0}
