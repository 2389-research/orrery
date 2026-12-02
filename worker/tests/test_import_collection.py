# ABOUTME: import_collection worker job (#137) — writes an outside flow's structured collection
# ABOUTME: through upsert_document: roles/parents/metadata, update-in-place, replace, no stealing.
import json
from types import SimpleNamespace

import pytest

from src.db import init_db, get_connection
from src.config import get_settings
from src.jobs.import_collection import import_collection

PATH = "docsum://ws1"


class FakeRelay:
    """Extraction = one entity per marker word present in the chunk."""
    async def complete(self, model, max_tokens, messages, **kw):
        text = messages[0]["content"]
        ents = [{"name": n, "type": "Concept"}
                for m, n in (("ALPHA", "alpha"), ("BETA", "beta")) if m in text]
        return SimpleNamespace(text=json.dumps({"entities": ents}))

    async def complete_structured(self, model, max_tokens, messages, **kw):
        raise AssertionError("classify must not run when domain_path is given")


def _db(tmp_path):
    db = str(tmp_path / "t.db")
    init_db(db)
    conn = get_connection(db)
    conn.execute("INSERT INTO collections (id, name, path, root_path, kind) "
                 "VALUES ('c', 'Spec summaries', ?, ?, 'docsum')", (PATH, PATH))
    conn.commit()
    return conn


def _cfg(docs, replace=False):
    return {"collection_id": "c", "path": PATH, "replace": replace,
            "domain_path": "product/specs", "documents": docs}


def _d(key, content, role="leaf", parent=None, **kw):
    d = {"key": key, "title": f"T {key}", "content": content, "role": role, "parent": parent,
         "emits_cooccurrence": None, "content_type": "doc_digest", "metadata": None}
    d.update(kw)
    return d


TREE = [_d("S", "root summary", role="root"),
        _d("S5", "section five ALPHA", role="group", parent="S"),
        _d("S5.2", "leaf ALPHA BETA", parent="S5", metadata={"decides": ["x"]})]


def _members(conn):
    return {r["source_path"]: dict(r) for r in conn.execute(
        "SELECT d.id, d.source_path, d.title, d.content_type, d.metadata, d.invalid_at, "
        "dc.role, dc.parent_path, dc.emits_cooccurrence FROM documents d "
        "JOIN document_collections dc ON dc.document_id = d.id WHERE dc.collection_id = 'c'")}


@pytest.mark.asyncio
async def test_import_writes_tree(tmp_path):
    conn = _db(tmp_path)
    res = await import_collection(conn, FakeRelay(), get_settings(), _cfg(TREE))
    assert res["actions"]["created"] == 3

    m = _members(conn)
    root, grp, leaf = m[f"{PATH}/S"], m[f"{PATH}/S5"], m[f"{PATH}/S5.2"]
    assert (root["role"], root["parent_path"]) == ("root", None)
    assert (grp["role"], grp["parent_path"]) == ("group", f"{PATH}/S")
    assert (leaf["role"], leaf["parent_path"]) == ("leaf", f"{PATH}/S5")
    # Default emits follows repos: leaves emit, summaries above them don't.
    assert (root["emits_cooccurrence"], grp["emits_cooccurrence"], leaf["emits_cooccurrence"]) == (0, 0, 1)
    assert leaf["content_type"] == "doc_digest"
    assert json.loads(leaf["metadata"]) == {"decides": ["x"]}
    # Extracted like any other document; the silo is the collection.
    assert conn.execute("SELECT COUNT(*) FROM entity_sources WHERE document_id = ?",
                        (leaf["id"],)).fetchone()[0] == 2
    assert conn.execute("SELECT silo_id FROM documents WHERE id = ?", (leaf["id"],)).fetchone()[0] == "c"
    assert conn.execute("SELECT document_count FROM collections WHERE id = 'c'").fetchone()[0] == 3


@pytest.mark.asyncio
async def test_reimport_updates_in_place(tmp_path):
    conn = _db(tmp_path)
    await import_collection(conn, FakeRelay(), get_settings(), _cfg(TREE))
    before = {p: r["id"] for p, r in _members(conn).items()}

    changed = [TREE[0], TREE[1], _d("S5.2", "leaf BETA only", parent="S5")]
    res = await import_collection(conn, FakeRelay(), get_settings(), _cfg(changed))
    assert res["actions"] == {"created": 0, "updated": 1, "skipped": 2, "conflict": 0}
    after = _members(conn)
    assert {p: r["id"] for p, r in after.items()} == before   # same identities
    assert after[f"{PATH}/S5.2"]["role"] == "leaf"            # membership survives the update


@pytest.mark.asyncio
async def test_replace_soft_deletes_missing_members(tmp_path):
    conn = _db(tmp_path)
    await import_collection(conn, FakeRelay(), get_settings(), _cfg(TREE))
    res = await import_collection(conn, FakeRelay(), get_settings(), _cfg(TREE[:2], replace=True))
    assert res["deleted"] == 1
    gone = conn.execute("SELECT invalid_at FROM documents WHERE source_path = ?",
                        (f"{PATH}/S5.2",)).fetchone()[0]
    assert gone is not None
    assert conn.execute("SELECT document_count FROM collections WHERE id = 'c'").fetchone()[0] == 2


@pytest.mark.asyncio
async def test_without_replace_missing_members_stay(tmp_path):
    conn = _db(tmp_path)
    await import_collection(conn, FakeRelay(), get_settings(), _cfg(TREE))
    res = await import_collection(conn, FakeRelay(), get_settings(), _cfg(TREE[:2]))
    assert res["deleted"] == 0
    assert _members(conn)[f"{PATH}/S5.2"]["invalid_at"] is None


@pytest.mark.asyncio
async def test_never_adopts_a_document_from_another_collection(tmp_path):
    """upsert_document adopts any unowned doc at the same source_path and rewrites its
    membership. An import must not pull a document out of a different collection."""
    conn = _db(tmp_path)
    conn.execute("INSERT INTO collections (id, name, path, root_path) VALUES ('other','o','o','o')")
    conn.execute("INSERT INTO documents (id, title, content, content_hash, source_path, silo_id) "
                 "VALUES ('foreign', 'f', 'x', 'h', ?, 'other')", (f"{PATH}/S",))
    conn.execute("INSERT INTO document_collections (document_id, collection_id, role) "
                 "VALUES ('foreign', 'other', 'leaf')")
    conn.commit()

    res = await import_collection(conn, FakeRelay(), get_settings(), _cfg(TREE))
    assert res["actions"]["conflict"] == 1
    row = conn.execute("SELECT collection_id FROM document_collections WHERE document_id = 'foreign'").fetchone()
    assert row[0] == "other"
    assert conn.execute("SELECT content FROM documents WHERE id = 'foreign'").fetchone()[0] == "x"


@pytest.mark.asyncio
async def test_never_strips_a_second_membership(tmp_path):
    """A doc in this collection AND another one: on a content change upsert_document drops
    every membership, so the import must refuse it rather than pull it out of the other."""
    conn = _db(tmp_path)
    await import_collection(conn, FakeRelay(), get_settings(), _cfg(TREE))
    leaf_id = _members(conn)[f"{PATH}/S5.2"]["id"]
    conn.execute("INSERT INTO collections (id, name, path, root_path) VALUES ('x','x','x','x')")
    conn.execute("INSERT INTO document_collections (document_id, collection_id, role) VALUES (?, 'x', 'leaf')",
                 (leaf_id,))
    conn.commit()

    changed = TREE[:2] + [_d("S5.2", "new body BETA", parent="S5")]
    res = await import_collection(conn, FakeRelay(), get_settings(), _cfg(changed))
    assert res["conflicts"] == ["S5.2"]
    assert conn.execute("SELECT COUNT(*) FROM document_collections WHERE document_id = ? AND collection_id = 'x'",
                        (leaf_id,)).fetchone()[0] == 1


@pytest.mark.asyncio
async def test_reimport_retypes_unchanged_document(tmp_path):
    conn = _db(tmp_path)
    await import_collection(conn, FakeRelay(), get_settings(), _cfg(TREE))
    retyped = TREE[:2] + [dict(TREE[2], content_type="section_digest")]
    await import_collection(conn, FakeRelay(), get_settings(), _cfg(retyped))
    assert _members(conn)[f"{PATH}/S5.2"]["content_type"] == "section_digest"


@pytest.mark.asyncio
async def test_run_records_result_on_the_job(tmp_path):
    from src.jobs.import_collection import run_import_collection
    import src.jobs.import_collection as mod
    conn = _db(tmp_path)
    conn.execute("INSERT INTO jobs (id, type, target, status, config) VALUES ('j', 'import_collection', 'c', 'running', ?)",
                 (json.dumps(_cfg(TREE)),))
    conn.commit()
    db_path = conn.execute("PRAGMA database_list").fetchone()[2]
    conn.close()

    orig = mod.Relay.from_settings
    mod.Relay.from_settings = classmethod(lambda cls, s, **kw: FakeRelay())
    try:
        await run_import_collection({"id": "j", "config": json.dumps(_cfg(TREE))}, db_path)
    finally:
        mod.Relay.from_settings = orig
    conn = get_connection(db_path)
    result = json.loads(conn.execute("SELECT result FROM jobs WHERE id = 'j'").fetchone()[0])
    assert result["actions"]["created"] == 3 and result["conflicts"] == []


@pytest.mark.asyncio
async def test_reimport_moves_unchanged_document_in_tree(tmp_path):
    """upsert_document skips an unchanged body without touching membership; a re-import
    that only re-parents a document must still land the new parent."""
    conn = _db(tmp_path)
    tree = TREE + [_d("S6", "section six", role="group", parent="S")]
    await import_collection(conn, FakeRelay(), get_settings(), _cfg(tree))
    moved = tree[:2] + [_d("S5.2", "leaf ALPHA BETA", parent="S6", metadata={"decides": ["x"]})] + tree[3:]
    res = await import_collection(conn, FakeRelay(), get_settings(), _cfg(moved))
    assert res["actions"]["skipped"] == 4
    assert _members(conn)[f"{PATH}/S5.2"]["parent_path"] == f"{PATH}/S6"
