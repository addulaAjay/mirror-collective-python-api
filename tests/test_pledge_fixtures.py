"""Shared pledge-1.0 fixtures (one set of files for the backend contract test
and the app's __DEV__ fixture source).

contracts/pledge-1.0/fixtures/{state,votes}/<name>.json hold the exact HTTP
status and body the live routes return for each scenario. This test replays
every scenario through the real routes over fake DynamoDB and fails if a
committed file drifts. Regenerate with:

    PLEDGE_WRITE_FIXTURES=1 pytest tests/test_pledge_fixtures.py
"""

from __future__ import annotations

import json
import os
from datetime import timedelta
from pathlib import Path
from typing import Any, Callable, Dict, Tuple

import pytest

from src.app.core import feature_flags as ff
from tests.test_pledge_routes import (  # noqa: F401  (pytest fixtures)
    CANDIDATE_KEYS,
    CLOSES,
    CYCLE_KEYS,
    LATEST_KEYS,
    OPENS,
    SECOND,
    STATE,
    STATE_KEYS,
    USER,
    client,
    env,
    make_cycle,
    published,
    seed,
    seed_vote,
    vote,
)

ROOT = Path(__file__).resolve().parents[1] / "contracts" / "pledge-1.0" / "fixtures"
STATE_DIR = ROOT / "state"
VOTES_DIR = ROOT / "votes"
_WRITE = os.environ.get("PLEDGE_WRITE_FIXTURES") == "1"

Result = Tuple[int, Dict[str, Any]]
Scenario = Callable[[Any, Dict[str, Any]], Result]
AFTER_RESULTS = CLOSES + timedelta(days=3)


def _state(client) -> Result:  # noqa: F811
    r = client.get(STATE)
    return r.status_code, r.json()


def _at(env, when) -> None:  # noqa: F811
    env["clock"].now = when


# ── /state ──────────────────────────────────────────────────────────────────


def state_no_cycle(client, env) -> Result:  # noqa: F811
    return _state(client)


def state_upcoming(client, env) -> Result:  # noqa: F811
    seed(env, make_cycle())
    _at(env, OPENS - timedelta(days=5))
    return _state(client)


def state_voting_open_not_voted(client, env) -> Result:  # noqa: F811
    seed(env, make_cycle())
    return _state(client)


def state_voting_open_voted(client, env) -> Result:  # noqa: F811
    seed(env, make_cycle())
    seed_vote(env, USER, "women-cancer")
    return _state(client)


def state_voting_open_not_eligible(client, env) -> Result:  # noqa: F811
    seed(env, make_cycle())
    env["entitlement"].entitled = False
    return _state(client)


def state_voting_closed(client, env) -> Result:  # noqa: F811
    seed(env, make_cycle())
    seed_vote(env, USER, "women-cancer")
    _at(env, CLOSES + timedelta(hours=1))
    return _state(client)


def state_results_pending_donation(client, env) -> Result:  # noqa: F811
    seed(env, published())
    seed_vote(env, USER, "animal-welfare")
    _at(env, AFTER_RESULTS)
    return _state(client)


def state_results_completed_donation(client, env) -> Result:  # noqa: F811
    seed(env, published(donation_amount_cents=120_000, donation_status="completed"))
    seed_vote(env, USER, "animal-welfare")
    _at(env, AFTER_RESULTS)
    return _state(client)


# ── POST votes ──────────────────────────────────────────────────────────────


def _vote(client, **kw) -> Result:  # noqa: F811
    r = vote(client, **kw)
    return r.status_code, r.json()


def vote_created(client, env) -> Result:  # noqa: F811
    seed(env, make_cycle())
    return _vote(client, headers={"Idempotency-Key": "fixture-key-1"})


def vote_replay_same_cause(client, env) -> Result:  # noqa: F811
    seed(env, make_cycle())
    vote(client)
    env["clock"].now += timedelta(seconds=30)
    return _vote(client)


def error_already_voted(client, env) -> Result:  # noqa: F811
    seed(env, make_cycle())
    vote(client)
    return _vote(client, cause="women-cancer")


def error_voting_not_open(client, env) -> Result:  # noqa: F811
    seed(env, make_cycle())
    _at(env, OPENS - SECOND)
    return _vote(client)


def error_voting_closed(client, env) -> Result:  # noqa: F811
    seed(env, make_cycle())
    _at(env, CLOSES)
    return _vote(client)


def error_not_eligible(client, env) -> Result:  # noqa: F811
    seed(env, make_cycle())
    env["entitlement"].entitled = False
    return _vote(client)


def error_cycle_not_found(client, env) -> Result:  # noqa: F811
    return _vote(client, cycle_id="2030-Q1")


def error_invalid_cause(client, env) -> Result:  # noqa: F811
    seed(env, make_cycle())
    return _vote(client, cause="education")


def error_feature_disabled(client, env) -> Result:  # noqa: F811
    seed(env, make_cycle())
    ff.MIRROR_PLEDGE_ENABLED = False  # restored by the env fixture
    return _vote(client)


STATE_SCENARIOS: Dict[str, Scenario] = {
    f.__name__[len("state_") :]: f
    for f in (
        state_no_cycle,
        state_upcoming,
        state_voting_open_not_voted,
        state_voting_open_voted,
        state_voting_open_not_eligible,
        state_voting_closed,
        state_results_pending_donation,
        state_results_completed_donation,
    )
}
VOTE_SCENARIOS: Dict[str, Scenario] = {
    f.__name__: f
    for f in (
        vote_created,
        vote_replay_same_cause,
        error_already_voted,
        error_voting_not_open,
        error_voting_closed,
        error_not_eligible,
        error_cycle_not_found,
        error_invalid_cause,
        error_feature_disabled,
    )
}

_PHASES = ("no_cycle", "upcoming", "voting_open", "voting_closed", "results")

_EXPECTED_STATUS = {
    "vote_created": 201,
    "vote_replay_same_cause": 200,
    "error_already_voted": 409,
    "error_voting_not_open": 409,
    "error_voting_closed": 409,
    "error_not_eligible": 403,
    "error_cycle_not_found": 404,
    "error_invalid_cause": 422,
    "error_feature_disabled": 403,
}


def _check(directory: Path, name: str, status: int, body: Dict[str, Any]) -> None:
    current = {"status": status, "body": body}
    path = directory / f"{name}.json"
    if _WRITE:
        directory.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(current, indent=2, ensure_ascii=False) + "\n")
    assert path.exists(), f"missing {path}; regenerate (see module docstring)"
    assert json.loads(path.read_text()) == current


@pytest.mark.parametrize("name", sorted(STATE_SCENARIOS))
def test_state_fixture_matches_live_route(client, env, name):  # noqa: F811
    status, body = STATE_SCENARIOS[name](client, env)
    assert status == 200
    _assert_state_shape(body)
    assert body["phase"] == next(p for p in _PHASES if name.startswith(p))
    _check(STATE_DIR, name, status, body)


@pytest.mark.parametrize("name", sorted(VOTE_SCENARIOS))
def test_vote_fixture_matches_live_route(client, env, name):  # noqa: F811
    status, body = VOTE_SCENARIOS[name](client, env)
    assert status == _EXPECTED_STATUS[name]
    if name.startswith("error_"):
        assert body["error"] == name[len("error_") :]
        assert isinstance(body["message"], str)
    else:
        assert set(body) == {"vote", "created"}
        assert set(body["vote"]) == {"cause_id", "created_at"}
    _check(VOTES_DIR, name, status, body)


def test_fixture_sets_are_complete() -> None:
    assert {p.stem for p in STATE_DIR.glob("*.json")} == set(STATE_SCENARIOS)
    assert {p.stem for p in VOTES_DIR.glob("*.json")} == set(VOTE_SCENARIOS)


def test_fixtures_cover_every_phase() -> None:
    phases = {
        json.loads(p.read_text())["body"]["phase"] for p in STATE_DIR.glob("*.json")
    }
    assert phases == {
        "no_cycle",
        "upcoming",
        "voting_open",
        "voting_closed",
        "results",
    }


def test_fixtures_cover_both_donation_statuses() -> None:
    def latest(name: str) -> Dict[str, Any]:
        body = json.loads((STATE_DIR / f"{name}.json").read_text())["body"]
        return body["ledger"]["latest"]

    assert latest("results_pending_donation")["status"] == "pending"
    assert latest("results_pending_donation")["amount_cents"] is None
    assert latest("results_completed_donation")["status"] == "completed"
    assert latest("results_completed_donation")["amount_cents"] == 120_000


def _assert_state_shape(body: Dict[str, Any]) -> None:
    assert set(body) == STATE_KEYS
    assert body["contract_version"] == "pledge-1.0"
    assert body["contribution_percent"] == 2
    assert isinstance(body["eligible_to_vote"], bool)
    assert set(body["ledger"]) == {"total_donated_cents", "latest"}
    assert isinstance(body["ledger"]["total_donated_cents"], int)
    if body["ledger"]["latest"] is not None:
        assert set(body["ledger"]["latest"]) == LATEST_KEYS
        assert body["ledger"]["latest"]["status"] in ("pending", "completed")
    if body["my_vote"] is not None:
        assert set(body["my_vote"]) == {"cause_id", "created_at"}
    cycle = body["cycle"]
    if body["phase"] == "no_cycle":
        assert cycle is None
        return
    assert set(cycle) == CYCLE_KEYS
    assert len(cycle["candidates"]) == 3
    for candidate in cycle["candidates"]:
        assert set(candidate) == CANDIDATE_KEYS
    if body["phase"] != "results":
        assert cycle["winner_cause_id"] is None
