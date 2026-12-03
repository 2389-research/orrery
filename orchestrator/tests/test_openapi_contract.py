"""The published REST contract: `contracts/openapi.json` must match the app.

Outside consumers (the orrery-frontend repo generates its API types from it) pin this
file at an Orrery commit instead of running an orchestrator to ask. So it has to be
current on every commit: when a route or model changes, this fails until the file is
regenerated with

    UPDATE_OPENAPI=1 pytest tests/test_openapi_contract.py

and the diff lands in the same PR, where a reviewer can see the contract changed.
"""

import os
import pathlib
import subprocess
import sys

import pytest

OPENAPI = pathlib.Path(__file__).resolve().parents[2] / "contracts" / "openapi.json"


# Rendered in a fresh interpreter: other test modules register throwaway routes on the
# shared `app` at import time (e.g. test_query_id_middleware's /_qidtest_file), and those
# must not leak into the published contract.
_RENDER = ("import json, sys; from src.main import app; "
           "sys.stdout.write(json.dumps(app.openapi(), indent=1, sort_keys=True) + '\\n')")


def _render() -> bytes:
    orchestrator = pathlib.Path(__file__).resolve().parents[1]
    proc = subprocess.run([sys.executable, "-c", _RENDER], cwd=orchestrator,
                          capture_output=True, text=True)
    if proc.returncode != 0:
        pytest.fail(f"rendering the OpenAPI schema failed:\n{proc.stderr}")
    # Bytes, not text: read_text() would fold CRLF into LF and hide a re-encoded file.
    return proc.stdout.encode("utf-8")


def test_published_openapi_matches_the_app():
    current = _render()
    if os.environ.get("UPDATE_OPENAPI"):
        OPENAPI.write_bytes(current)
        pytest.skip(f"regenerated {OPENAPI} — review the diff")
    assert OPENAPI.exists(), f"{OPENAPI} is missing; regenerate with UPDATE_OPENAPI=1"
    assert OPENAPI.read_bytes() == current, (
        "the API changed but contracts/openapi.json did not; regenerate with "
        "UPDATE_OPENAPI=1 pytest tests/test_openapi_contract.py")
