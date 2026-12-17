"""Shared rr-1.1 practice fixtures (PLAN §3: one set of files for backend
contract tests and the app's mock client).

contracts/rr-1.1/fixtures/practice/<name>.json holds the exact HTTP response
body (and status) of the live routes for each scenario. This test replays
the scenario through the real routes over fake DynamoDB and fails if a
committed file drifts. Regenerate with:

    RR_WRITE_PRACTICE_FIXTURES=1 pytest tests/test_practice_fixtures.py

Kept in a ``practice/`` subdirectory so the snapshot-fixture globs (which
read ``fixtures/*.json``) do not pick these up.
"""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any, Callable, Dict, Tuple

import pytest

from scripts.generate_rr_fixtures import CASES, FIXTURES_DIR
from tests._contracts.app_practice_types import KNOWN_CODES
from tests.test_practice_contract import _assert_envelope, _assert_shape
from tests.test_practice_routes import (  # noqa: F401  (pytest fixtures)
    USER,
    _complete,
    _recommend,
    _seed,
    _store,
    client,
    env,
)

PRACTICE_DIR = FIXTURES_DIR / "practice"
_WRITE = os.environ.get("RR_WRITE_PRACTICE_FIXTURES") == "1"

Result = Tuple[int, Dict[str, Any]]


def _recommend_rising(client, env) -> Result:  # noqa: F811
    r = _recommend(client, _seed(env, "section6_rising_high"), "overwhelm")
    return r.status_code, r.json()


def _recommend_building_history(client, env) -> Result:  # noqa: F811
    r = _recommend(client, _seed(env, "first_observation"), "overwhelm")
    return r.status_code, r.json()


def _complete_success(client, env) -> Result:  # noqa: F811
    snap = _seed(env, "section6_rising_high")
    rec = _recommend(client, snap, "overwhelm").json()
    r = _complete(client, rec, helpful=True)
    return r.status_code, r.json()


def _error_no_eligible_practice(client, env) -> Result:  # noqa: F811
    prefs = asyncio.run(env["prefs"].get_or_default(USER))
    prefs.flags.no_breathwork = True
    prefs.disallow_types = ["cognitive"]
    asyncio.run(env["prefs"].upsert(prefs))
    r = _recommend(client, _seed(env, "agency_low"), "agency")
    return r.status_code, r.json()


def _error_stale_snapshot(client, env) -> Result:  # noqa: F811
    snap = _seed(env, "first_observation")
    _store(env, CASES["section6_rising_high"]().observations, tag="b")
    r = _recommend(client, snap, "overwhelm")
    return r.status_code, r.json()


SCENARIOS: Dict[str, Callable[[Any, Any], Result]] = {
    "recommend_rising": _recommend_rising,
    "recommend_building_history": _recommend_building_history,
    "complete_success": _complete_success,
    "error_no_eligible_practice": _error_no_eligible_practice,
    "error_stale_snapshot": _error_stale_snapshot,
}

# Frozen fixtures no live scenario produces any more. Kept on disk (not
# regenerated) because the app syncs this directory byte for byte and older
# app builds still decode these codes. cooldown_active: the rr-1.1 family
# cooldown was removed (practices are repeatable without limit).
LEGACY_FIXTURES = frozenset({"error_cooldown_active"})


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_practice_fixture_matches_live_route(client, env, name):  # noqa: F811
    status, body = SCENARIOS[name](client, env)
    current = {"status": status, "body": body}
    path = PRACTICE_DIR / f"{name}.json"
    if _WRITE:
        PRACTICE_DIR.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(current, indent=2, ensure_ascii=False) + "\n")
    assert path.exists(), f"missing {path}; regenerate (see module docstring)"
    assert json.loads(path.read_text()) == current


def test_fixture_set_is_complete() -> None:
    on_disk = {p.stem for p in PRACTICE_DIR.glob("*.json")}
    assert on_disk == set(SCENARIOS) | LEGACY_FIXTURES
    assert not LEGACY_FIXTURES & set(SCENARIOS)


def test_legacy_cooldown_fixture_is_frozen() -> None:
    body = json.loads((PRACTICE_DIR / "error_cooldown_active.json").read_text())
    assert body["status"] == 409
    assert body["body"]["error"] == "cooldown_active"
    assert body["body"]["next_eligible_at"]


def test_fixtures_cover_null_and_non_null_trend() -> None:
    def body(name: str) -> Dict[str, Any]:
        return json.loads((PRACTICE_DIR / f"{name}.json").read_text())["body"]

    assert body("recommend_rising")["trend_state"] == "rising"
    assert body("recommend_building_history")["trend_state"] is None


_SHAPES = {
    "recommend_rising": "RecommendPracticeResponseV11",
    "recommend_building_history": "RecommendPracticeResponseV11",
    "complete_success": "CompletePracticeResponseV11",
}


@pytest.mark.parametrize("name", sorted(set(SCENARIOS) | LEGACY_FIXTURES))
def test_fixture_matches_app_mirror(name: str) -> None:
    body = json.loads((PRACTICE_DIR / f"{name}.json").read_text())["body"]
    if name in _SHAPES:
        _assert_shape(_SHAPES[name], body)
    else:
        _assert_envelope(body)
        assert body["error"] in KNOWN_CODES
