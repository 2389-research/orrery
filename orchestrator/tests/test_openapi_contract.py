"""The published REST contract: `contracts/openapi.json` must match the app.

Outside consumers (the orrery-frontend repo generates its API types from it) pin this
file at an Orrery commit instead of running an orchestrator to ask. So it has to be
current on every commit: when a route or model changes, this fails until the file is
regenerated with

    UPDATE_OPENAPI=1 pytest tests/test_openapi_contract.py

and the diff lands in the same PR, where a reviewer can see the contract changed.
"""

import json
import os
import pathlib

import pytest

OPENAPI = pathlib.Path(__file__).resolve().parents[2] / "contracts" / "openapi.json"


def _render() -> str:
    from src.main import app
    return json.dumps(app.openapi(), indent=1, sort_keys=True) + "\n"


def test_published_openapi_matches_the_app():
    current = _render()
    if os.environ.get("UPDATE_OPENAPI"):
        OPENAPI.write_text(current)
        pytest.skip(f"regenerated {OPENAPI} — review the diff")
    assert OPENAPI.exists(), f"{OPENAPI} is missing; regenerate with UPDATE_OPENAPI=1"
    assert OPENAPI.read_text() == current, (
        "the API changed but contracts/openapi.json did not; regenerate with "
        "UPDATE_OPENAPI=1 pytest tests/test_openapi_contract.py")
