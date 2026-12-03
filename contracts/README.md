# contracts/

What Orrery promises to services built on top of it. Consumers pin these files at an
Orrery commit instead of running an orchestrator to discover them. The
[orrery-frontend](https://github.com/2389-research/orrery-frontend) repo is the first:
it generates its API types from `openapi.json` and renders `graph_v5_sample.json` in CI.

| File | What it is | Kept current by |
|---|---|---|
| `openapi.json` | The orchestrator's REST API (FastAPI's schema, sorted keys) | `orchestrator/tests/test_openapi_contract.py` fails until it matches the app |
| `graph_v5_golden.json` | The `GET /graph` payload (contract v5) for a fixed seeded graph, minus UMAP positions | `orchestrator/tests/test_graph_v5_contract.py` compares it exactly |
| `graph_v5_sample.json` | The same payload with positions, so a client can draw it | the same test checks it equals the golden apart from positions |

Changing the API or the graph payload therefore shows up as a diff here in the same PR.
The one exception is layout positions (`layout.positions`). They are UMAP output that varies
by build, so the golden leaves them out, and the sample is only checked for having every
collection and domain positioned. A change that moves or drops a domain's position needs no diff.
Regenerate deliberately and review the diff:

```bash
cd orchestrator
UPDATE_OPENAPI=1 pytest tests/test_openapi_contract.py
UPDATE_GRAPH_GOLDEN=1 pytest tests/test_graph_v5_contract.py
```

`GET /graph` is typed as an untyped object in `openapi.json`; its shape is the golden,
and `meta.schema_version` is its version.
