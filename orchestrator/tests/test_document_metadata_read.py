# ABOUTME: GET /documents/{id}?include=metadata returns the stored metadata (#137), so a reader
# ABOUTME: of an imported collection gets its structured fields without parsing rendered text.
import json

META = {"decides": ["use JWT"], "open": ["rotation period"], "occurred_at": "2026-11-30 12:00:00"}


def _seed(store):
    store.conn.execute("INSERT INTO documents (id, title, content, metadata) VALUES ('d1', 't', 'c', ?)",
                       (json.dumps(META),))
    store.conn.execute("INSERT INTO documents (id, title, content) VALUES ('d2', 't', 'c')")
    store.conn.commit()


def test_include_metadata_returns_it(test_client, test_store):
    _seed(test_store)
    assert test_client.get("/documents/d1?include=metadata").json()["metadata"] == META


def test_include_metadata_null_when_absent(test_client, test_store):
    _seed(test_store)
    assert test_client.get("/documents/d2?include=metadata").json()["metadata"] is None


def test_include_tolerates_spaces(test_client, test_store):
    _seed(test_store)
    assert test_client.get("/documents/d1?include=foo,%20metadata").json()["metadata"] == META


def test_metadata_is_opt_in(test_client, test_store):
    # The default read exposes only curated facets (see test_work_unit_facets).
    _seed(test_store)
    assert "metadata" not in test_client.get("/documents/d1").json()
