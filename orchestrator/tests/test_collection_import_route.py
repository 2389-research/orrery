# ABOUTME: POST /collections/import — generic structured-collection import for outside ingest
# ABOUTME: flows (#137). The route validates + get-or-creates the collection + enqueues the job.


def _doc(key, role="leaf", parent=None, **kw):
    d = {"key": key, "title": f"T {key}", "content": f"content of {key}", "role": role}
    if parent is not None:
        d["parent"] = parent
    d.update(kw)
    return d


def _body(**kw):
    b = {"name": "Spec summaries", "kind": "docsum", "path": "docsum://ws1",
         "documents": [_doc("S", role="root"), _doc("S5", role="group", parent="S"),
                       _doc("S5.2", parent="S5", metadata={"decides": ["x"]})]}
    b.update(kw)
    return b


def test_import_creates_collection_and_enqueues_job(test_client, test_store):
    r = test_client.post("/collections/import", json=_body())
    assert r.status_code == 202, r.text
    body = r.json()
    coll = test_store.collections.get_by_path("docsum://ws1")
    assert coll is not None and coll["id"] == body["collection_id"]
    assert coll["kind"] == "docsum" and coll["name"] == "Spec summaries"

    job = test_store.jobs.get(body["job_id"])
    assert job.type == "import_collection"
    assert job.config["collection_id"] == coll["id"]
    assert job.config["path"] == "docsum://ws1"
    assert job.config["replace"] is False
    keys = [d["key"] for d in job.config["documents"]]
    assert keys == ["S", "S5", "S5.2"]
    leaf = job.config["documents"][2]
    assert leaf["parent"] == "S5" and leaf["metadata"] == {"decides": ["x"]}


def test_import_reuses_collection_on_reimport(test_client, test_store):
    a = test_client.post("/collections/import", json=_body()).json()
    b = test_client.post("/collections/import", json=_body(replace=True)).json()
    assert a["collection_id"] == b["collection_id"] and a["job_id"] != b["job_id"]
    assert test_store.jobs.get(b["job_id"]).config["replace"] is True
    n = test_store.conn.execute(
        "SELECT COUNT(*) FROM collections WHERE path = 'docsum://ws1'").fetchone()[0]
    assert n == 1


def test_import_refuses_a_path_owned_by_another_kind(test_client, test_store):
    test_store.collections.create("repo1", "r", "docsum://ws1", "/r", kind="git_repo")
    r = test_client.post("/collections/import", json=_body())
    assert r.status_code == 409


def test_import_provenance_override(test_client, test_store):
    r = test_client.post("/collections/import", json=_body(provenance_kind="human_reviewed"))
    cid = r.json()["collection_id"]
    kind = test_store.conn.execute(
        "SELECT kind FROM silo_kind WHERE silo_id = ?", (cid,)).fetchone()[0]
    assert kind == "human_reviewed"


def test_import_rejects_duplicate_keys(test_client):
    r = test_client.post("/collections/import", json=_body(documents=[_doc("a"), _doc("a")]))
    assert r.status_code == 422


def test_import_rejects_unknown_parent(test_client):
    r = test_client.post("/collections/import", json=_body(documents=[_doc("a", parent="nope")]))
    assert r.status_code == 422


def test_import_rejects_parent_cycle(test_client):
    r = test_client.post("/collections/import", json=_body(
        documents=[_doc("a", role="group", parent="b"), _doc("b", role="group", parent="a")]))
    assert r.status_code == 422


def test_import_rejects_bad_role_and_empty(test_client):
    assert test_client.post("/collections/import", json=_body(
        documents=[_doc("a", role="chapter")])).status_code == 422
    assert test_client.post("/collections/import", json=_body(documents=[])).status_code == 422


def test_import_rejects_builtin_kinds(test_client, test_store):
    """A built-in flow's kind would pass the same-kind check against that flow's collection
    and let an import (with replace) soft-delete a repo's documents."""
    test_store.collections.create("repo1", "r", "/src/app", "/src/app", kind="git_repo")
    for kind in ("git_repo", "meridian", "ccvault", "horton", "tracker_run", "pdf"):
        r = test_client.post("/collections/import", json=_body(kind=kind, path="/src/app", replace=True))
        assert r.status_code == 422, kind


def test_import_rejects_unknown_provenance_kind(test_client):
    r = test_client.post("/collections/import", json=_body(provenance_kind="made_up"))
    assert r.status_code == 422


def test_reimport_updates_name_and_provenance(test_client, test_store):
    cid = test_client.post("/collections/import", json=_body()).json()["collection_id"]
    test_client.post("/collections/import", json=_body(name="Renamed", provenance_kind="agent_report"))
    row = test_store.conn.execute(
        "SELECT name, provenance_kind FROM collections WHERE id = ?", (cid,)).fetchone()
    assert (row[0], row[1]) == ("Renamed", "agent_report")
    # Omitting provenance_kind on a later import keeps the one already set.
    test_client.post("/collections/import", json=_body())
    assert test_store.conn.execute(
        "SELECT provenance_kind FROM collections WHERE id = ?", (cid,)).fetchone()[0] == "agent_report"


def test_trailing_slash_is_the_same_collection(test_client):
    a = test_client.post("/collections/import", json=_body(path="docsum://ws1")).json()
    b = test_client.post("/collections/import", json=_body(path="docsum://ws1/")).json()
    assert a["collection_id"] == b["collection_id"]


def test_import_rejects_empty_domain_path(test_client):
    assert test_client.post("/collections/import", json=_body(domain_path="")).status_code == 422


def test_import_rejects_slash_in_key(test_client):
    # source_path is <path>/<key>; a '/' in a key would let one key shadow another's subtree.
    r = test_client.post("/collections/import", json=_body(documents=[_doc("a/b")]))
    assert r.status_code == 422
