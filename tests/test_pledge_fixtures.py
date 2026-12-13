"""Shared pledge-1.1 fixtures (one set of files for the backend contract test
and the app's __DEV__ fixture source).

contracts/pledge-1.1/fixtures/{state,votes}/<name>.json hold the exact HTTP
status and body the live routes return for each scenario. This test replays
every scenario through the real routes over fake DynamoDB and fails if a
committed file drifts. Regenerate with:

    PLEDGE_WRITE_FIXTURES=1 pytest tests/test_pledge_fixtures.py

contracts/pledge-1.0/fixtures is the frozen B2 set, kept for app builds that
still read it. It is never regenerated; instead every pledge-1.0 file is
checked to be the matching pledge-1.1 file with the 1.1 additions removed,
which is what "pledge-1.1 is additive" means.
"""

from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, Tuple
from unittest.mock import AsyncMock, patch

import pytest

from src.app.core import entitlements as ent
from src.app.core import feature_flags as ff
from src.app.models.pledge import PledgeVote
from tests.test_pledge_routes import (  # noqa: F401  (pytest fixtures)
    CANDIDATE_KEYS,
    CLOSES,
    CYCLE_KEYS,
    ENTRY_KEYS,
    LEDGER_KEYS,
    OPENS,
    SECOND,
    STATE,
    STATE_KEYS,
    USER,
    _year_of_cycles,
    client,
    env,
    make_cycle,
    published,
    seed,
    seed_vote,
    vote,
)

CONTRACTS = Path(__file__).resolve().parents[1] / "contracts"
ROOT = CONTRACTS / "pledge-1.1" / "fixtures"
STATE_DIR = ROOT / "state"
VOTES_DIR = ROOT / "votes"
LEGACY_ROOT = CONTRACTS / "pledge-1.0" / "fixtures"
CONTRACT_VERSION = "pledge-1.1"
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


def state_voting_open_not_eligible_trial(client, env) -> Result:  # noqa: F811
    # The real is_paid_member against an in-app trial profile: a trial
    # unlocks Echo Vault but not voting.
    seed(env, make_cycle())
    trial = SimpleNamespace(
        user_id=USER,
        subscription_tier="trial",
        subscription_status="trial",
        trial_expires_at="2099-01-01T00:00:00Z",
        primary_subscription_id=None,
    )
    env["entitlement"].delegate = ent.is_paid_member
    with (
        patch.object(ent._dynamodb, "get_user_profile", AsyncMock(return_value=trial)),
        patch.object(ent._dynamodb, "query_items", AsyncMock(return_value=[])),
    ):
        return _state(client)


def state_voting_open_with_history(client, env) -> Result:  # noqa: F811
    # Q4 2026 sent before B3 (no date on file), Q1 2027 Donation Sent with
    # its date and receipt, Q2 2027 voting open.
    seed(env, *_year_of_cycles())
    q2_vote = PledgeVote("2027-Q2", USER, "mental-health", "2027-04-05T15:30:00Z")
    asyncio.run(env["votes"].put_if_absent(q2_vote))
    _at(env, datetime(2027, 4, 10, 12, 0, tzinfo=timezone.utc))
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
    seed(
        env,
        published(
            donation_amount_cents=120_000,
            donation_status="completed",
            donation_sent_at="2027-02-10T17:00:00Z",
            donation_receipt_status="received",
        ),
    )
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
        state_voting_open_not_eligible_trial,
        state_voting_open_with_history,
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
    assert latest("results_pending_donation")["sent_at"] is None
    assert latest("results_completed_donation")["status"] == "completed"
    assert latest("results_completed_donation")["amount_cents"] == 120_000
    assert latest("results_completed_donation")["sent_at"] == "2027-02-10T17:00:00Z"
    assert latest("results_completed_donation")["receipt_status"] == "received"


def _body(directory: Path, name: str) -> Dict[str, Any]:
    return json.loads((directory / f"{name}.json").read_text())["body"]


def test_multi_quarter_history_fixture() -> None:
    body = _body(STATE_DIR, "voting_open_with_history")
    assert body["phase"] == "voting_open"
    assert body["cycle"]["cycle_id"] == "2027-Q2"
    history = body["ledger"]["history"]
    assert [e["label"] for e in history] == ["Q1 2027", "Q4 2026"]
    assert body["ledger"]["latest"] == history[0]
    q1 = history[0]
    assert (q1["status"], q1["sent_at"], q1["receipt_status"]) == (
        "completed",
        "2027-02-10T17:00:00Z",
        "received",
    )


def test_trial_fixture_is_not_eligible() -> None:
    assert (
        _body(STATE_DIR, "voting_open_not_eligible_trial")["eligible_to_vote"] is False
    )


# ── pledge-1.0 (frozen) is pledge-1.1 minus the additions ───────────────────

_ADDED_ENTRY_KEYS = ("sent_at", "receipt_status")


def _as_pledge_1_0(body: Dict[str, Any]) -> Dict[str, Any]:
    ledger = {k: v for k, v in body["ledger"].items() if k != "history"}
    if ledger["latest"] is not None:
        ledger["latest"] = {
            k: v for k, v in ledger["latest"].items() if k not in _ADDED_ENTRY_KEYS
        }
    return {**body, "contract_version": "pledge-1.0", "ledger": ledger}


@pytest.mark.parametrize(
    "name", sorted(p.stem for p in (LEGACY_ROOT / "state").glob("*.json"))
)
def test_pledge_1_0_state_fixtures_are_a_subset_of_1_1(name) -> None:
    assert _body(LEGACY_ROOT / "state", name) == _as_pledge_1_0(_body(STATE_DIR, name))


@pytest.mark.parametrize(
    "name", sorted(p.stem for p in (LEGACY_ROOT / "votes").glob("*.json"))
)
def test_pledge_1_0_vote_fixtures_keep_status_and_shape(name) -> None:
    old = json.loads((LEGACY_ROOT / "votes" / f"{name}.json").read_text())
    new = json.loads((VOTES_DIR / f"{name}.json").read_text())
    assert old["status"] == new["status"]
    assert set(old["body"]) == set(new["body"])
    if "error" in old["body"]:
        assert old["body"]["error"] == new["body"]["error"]
    else:
        assert old["body"] == new["body"]


def test_pledge_1_0_fixture_set_is_unchanged() -> None:
    # Frozen: the 1.0 set is neither extended nor regenerated.
    assert len(list((LEGACY_ROOT / "state").glob("*.json"))) == 8
    assert len(list((LEGACY_ROOT / "votes").glob("*.json"))) == 9


def _assert_state_shape(body: Dict[str, Any]) -> None:
    assert set(body) == STATE_KEYS
    assert body["contract_version"] == CONTRACT_VERSION
    assert body["contribution_percent"] == 2
    assert isinstance(body["eligible_to_vote"], bool)
    ledger = body["ledger"]
    assert set(ledger) == LEDGER_KEYS
    assert isinstance(ledger["total_donated_cents"], int)
    assert isinstance(ledger["history"], list)
    assert ledger["latest"] == (ledger["history"][0] if ledger["history"] else None)
    for entry in ledger["history"]:
        assert set(entry) == ENTRY_KEYS
        assert entry["status"] in ("pending", "completed")
        assert entry["receipt_status"] in (None, "pending", "received")
        if entry["status"] != "completed":
            assert entry["amount_cents"] is None
            assert entry["sent_at"] is None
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
