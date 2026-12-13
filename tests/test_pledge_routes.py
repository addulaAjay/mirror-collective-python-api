"""Mirror Pledge routes, contract pledge-1.1 (B2, B3).

GET /api/pledge/state and POST /api/pledge/cycles/{cycle_id}/votes through
the real service and repos over fake DynamoDB. The entitlement check and the
clock are injected; the rollout flag is the real one.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterator, Optional

import pytest
from fastapi.testclient import TestClient

from src.app.api import erasure_gate
from src.app.api.erasure_gate import is_account_erased as real_is_account_erased
from src.app.api.pledge_routes import get_clock, get_pledge_service
from src.app.core import feature_flags as ff
from src.app.core.security import get_current_user
from src.app.handler import app
from src.app.models.pledge import PledgeCandidate, PledgeCycle, PledgeVote
from src.app.repositories.pattern_observation_repo import PatternObservationRepo
from src.app.repositories.pledge_cycle_repo import PledgeCycleRepo
from src.app.repositories.pledge_vote_repo import PledgeVoteRepo
from src.app.services.pledge.cause_catalog import load_cause_catalog
from src.app.services.pledge.pledge_service import PledgeService
from tests._fakes.fake_dynamodb import FakeAioSession, FakeTable

USER = "pledge-user-1"
TESTER = "pledge-tester-1"
CYCLES = "mc_pledge_cycles-test"
VOTES = "mc_pledge_votes-test"

STATE = "/api/pledge/state"

OPENS = datetime(2027, 1, 1, 5, 0, tzinfo=timezone.utc)
CLOSES = datetime(2027, 1, 22, 5, 0, tzinfo=timezone.utc)
DURING = datetime(2027, 1, 10, 12, 0, tzinfo=timezone.utc)
SECOND = timedelta(seconds=1)

STATE_KEYS = {
    "contract_version",
    "phase",
    "contribution_percent",
    "cycle",
    "my_vote",
    "eligible_to_vote",
    "ledger",
}
CYCLE_KEYS = {
    "cycle_id",
    "label",
    "vote_opens_at",
    "vote_closes_at",
    "results_published_at",
    "candidates",
    "winner_cause_id",
}
CANDIDATE_KEYS = {"cause_id", "name", "description", "icon", "partner_name"}
LATEST_KEYS = {
    "cycle_id",
    "label",
    "cause_id",
    "cause_name",
    "partner_name",
    "amount_cents",
    "status",
    "sent_at",
    "receipt_status",
}
# Each ledger.history item has the same shape as ledger.latest.
ENTRY_KEYS = LATEST_KEYS
LEDGER_KEYS = {"total_donated_cents", "latest", "history"}


def _iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


def _votes_path(cycle_id: str = "2027-Q1") -> str:
    return f"/api/pledge/cycles/{cycle_id}/votes"


def make_cycle(cycle_id: str = "2027-Q1", **overrides: Any) -> PledgeCycle:
    fields: Dict[str, Any] = dict(
        cycle_id=cycle_id,
        label="Q1 2027",
        vote_opens_at=_iso(OPENS),
        vote_closes_at=_iso(CLOSES),
        candidates=(
            PledgeCandidate("mental-health", "Mental Health Partner", "agr-001"),
            PledgeCandidate("animal-welfare", "Best Friends Animal Society", "agr-002"),
            PledgeCandidate("women-cancer", "SHARE Cancer Support", "agr-003"),
        ),
        created_at="2026-12-13T00:00:00Z",
        updated_at="2026-12-13T00:00:00Z",
    )
    fields.update(overrides)
    return PledgeCycle(**fields)


def published(cycle_id: str = "2027-Q1", **overrides: Any) -> PledgeCycle:
    fields: Dict[str, Any] = dict(
        results_published_at=_iso(CLOSES + timedelta(hours=2)),
        winner_cause_id="animal-welfare",
        tallies={"mental-health": 3, "animal-welfare": 5, "women-cancer": 1},
    )
    fields.update(overrides)
    return make_cycle(cycle_id, **fields)


class _Clock:
    def __init__(self) -> None:
        self.now = DURING

    def __call__(self) -> datetime:
        return self.now


class _User:
    def __init__(self) -> None:
        self.id = USER

    async def __call__(self) -> Dict[str, Any]:
        return {"id": self.id, "sub": self.id}


class _Entitlement:
    """Stand-in for entitlements.is_paid_member. ``delegate`` routes the call
    to a real predicate instead (the trial fixture uses the real rule)."""

    def __init__(self) -> None:
        self.entitled = True
        self.calls = 0
        self.delegate: Optional[Any] = None

    async def __call__(self, user_id: str) -> bool:
        self.calls += 1
        if self.delegate is not None:
            return await self.delegate(user_id)
        return self.entitled


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    monkeypatch.setenv("DYNAMODB_PLEDGE_CYCLES_TABLE", CYCLES)
    monkeypatch.setenv("DYNAMODB_PLEDGE_VOTES_TABLE", VOTES)
    monkeypatch.setenv("MIRROR_PLEDGE_TESTER_IDS", TESTER)
    monkeypatch.setattr(ff, "MIRROR_PLEDGE_ENABLED", True)
    tables = {
        CYCLES: FakeTable(primary_key=["cycle_id"]),
        VOTES: FakeTable(primary_key=["cycle_id", "user_id"]),
    }
    session = FakeAioSession(tables)
    cycles = PledgeCycleRepo(session=session)
    votes = PledgeVoteRepo(session=session)
    entitlement = _Entitlement()
    service = PledgeService(
        cycles=cycles,
        votes=votes,
        catalog=load_cause_catalog(),
        is_eligible=entitlement,
        is_tester=ff.is_mirror_pledge_tester,
    )
    return {
        "tables": tables,
        "cycles": cycles,
        "votes": votes,
        "service": service,
        "entitlement": entitlement,
        "clock": _Clock(),
        "user": _User(),
    }


@pytest.fixture
def client(env: Dict[str, Any]) -> Iterator[TestClient]:
    overrides: Dict[Any, Any] = {
        get_current_user: env["user"],
        get_pledge_service: lambda: env["service"],
        get_clock: lambda: env["clock"],
    }
    app.dependency_overrides.update(overrides)
    try:
        with TestClient(app, raise_server_exceptions=False) as c:
            yield c
    finally:
        for dep in overrides:
            app.dependency_overrides.pop(dep, None)


def seed(env: Dict[str, Any], *cycles: PledgeCycle) -> None:
    for c in cycles:
        asyncio.run(env["cycles"].put(c))


def seed_vote(env: Dict[str, Any], user: str, cause: str, cycle_id="2027-Q1") -> None:
    vote = PledgeVote(cycle_id, user, cause, created_at=_iso(DURING - SECOND))
    asyncio.run(env["votes"].put_if_absent(vote))


def vote(client: TestClient, cause: Any = "mental-health", cycle_id="2027-Q1", **kw):
    return client.post(_votes_path(cycle_id), json={"cause_id": cause}, **kw)


# ── GET /state: shape and phases ────────────────────────────────────────────


def test_state_no_cycle(client):
    r = client.get(STATE)
    assert r.status_code == 200
    body = r.json()
    assert set(body) == STATE_KEYS
    assert body["contract_version"] == "pledge-1.1"
    assert body["contribution_percent"] == 2
    assert body["phase"] == "no_cycle"
    assert body["cycle"] is None
    assert body["my_vote"] is None
    assert body["eligible_to_vote"] is True
    assert body["ledger"] == {"total_donated_cents": 0, "latest": None, "history": []}


@pytest.mark.parametrize(
    "now,phase",
    [
        (OPENS - SECOND, "upcoming"),
        (OPENS, "voting_open"),
        (CLOSES - SECOND, "voting_open"),
        (CLOSES, "voting_closed"),
    ],
)
def test_state_phase_at_boundaries(client, env, now, phase):
    seed(env, make_cycle())
    env["clock"].now = now
    body = client.get(STATE).json()
    assert body["phase"] == phase
    assert body["cycle"]["winner_cause_id"] is None


def test_state_cycle_shape_and_candidates_from_catalog(client, env):
    seed(env, make_cycle())
    cycle = client.get(STATE).json()["cycle"]
    assert set(cycle) == CYCLE_KEYS
    assert cycle["cycle_id"] == "2027-Q1"
    assert cycle["label"] == "Q1 2027"
    assert cycle["vote_opens_at"] == "2027-01-01T05:00:00Z"
    assert cycle["vote_closes_at"] == "2027-01-22T05:00:00Z"
    assert cycle["results_published_at"] is None
    assert len(cycle["candidates"]) == 3
    first = cycle["candidates"][0]
    assert set(first) == CANDIDATE_KEYS
    assert first == {
        "cause_id": "mental-health",
        "name": "Mental Health",
        "description": (
            "Promoting awareness, reducing stigma, and expanding access to "
            "mental health support."
        ),
        "icon": "mental",
        "partner_name": "Mental Health Partner",
    }


def test_state_never_returns_tallies_or_agreement_refs(client, env):
    seed(env, published())
    env["clock"].now = CLOSES + timedelta(days=1)
    text = client.get(STATE).text
    assert "tallies" not in text
    assert "partner_agreement_ref" not in text
    assert "agr-00" not in text


def test_state_results(client, env):
    seed(env, published())
    env["clock"].now = CLOSES + timedelta(days=1)
    body = client.get(STATE).json()
    assert body["phase"] == "results"
    assert body["cycle"]["winner_cause_id"] == "animal-welfare"
    assert body["cycle"]["results_published_at"] == "2027-01-22T07:00:00Z"
    assert body["ledger"]["latest"] == {
        "cycle_id": "2027-Q1",
        "label": "Q1 2027",
        "cause_id": "animal-welfare",
        "cause_name": "Animal’s Welfare",
        "partner_name": "Best Friends Animal Society",
        "amount_cents": None,
        "status": "pending",
        "sent_at": None,
        "receipt_status": None,
    }
    assert body["ledger"]["history"] == [body["ledger"]["latest"]]
    assert body["ledger"]["total_donated_cents"] == 0


def test_pending_donation_hides_its_amount(client, env):
    seed(env, published(donation_amount_cents=60_000, donation_status="pending"))
    env["clock"].now = CLOSES + timedelta(days=1)
    latest = client.get(STATE).json()["ledger"]["latest"]
    assert latest["status"] == "pending"
    assert latest["amount_cents"] is None


def test_ledger_total_sums_completed_non_test_donations(client, env):
    q4 = published(
        "2026-Q4",
        label="Q4 2026",
        vote_opens_at="2026-10-01T04:00:00Z",
        vote_closes_at="2026-10-22T04:00:00Z",
        results_published_at="2026-10-23T00:00:00Z",
        donation_amount_cents=60_000,
        donation_status="completed",
    )
    q1 = published(donation_amount_cents=120_000, donation_status="completed")
    q2_pending = published(
        "2027-Q2",
        label="Q2 2027",
        vote_opens_at="2027-04-01T04:00:00Z",
        vote_closes_at="2027-04-22T04:00:00Z",
        results_published_at="2027-04-23T00:00:00Z",
        donation_amount_cents=999_999,
        donation_status="pending",
    )
    test_cycle = published(
        "test-2027-Q1", donation_amount_cents=777_777, donation_status="completed"
    )
    seed(env, q4, q1, q2_pending, test_cycle)
    env["clock"].now = datetime(2027, 5, 1, tzinfo=timezone.utc)
    ledger = client.get(STATE).json()["ledger"]
    assert ledger["total_donated_cents"] == 180_000
    assert ledger["latest"]["cycle_id"] == "2027-Q2"
    assert ledger["latest"]["status"] == "pending"


def test_ledger_latest_is_last_published_even_when_a_new_cycle_is_upcoming(client, env):
    q1 = published(donation_amount_cents=120_000, donation_status="completed")
    q2 = make_cycle(
        "2027-Q2",
        label="Q2 2027",
        vote_opens_at="2027-04-01T04:00:00Z",
        vote_closes_at="2027-04-22T04:00:00Z",
    )
    seed(env, q1, q2)
    env["clock"].now = datetime(2027, 3, 1, tzinfo=timezone.utc)
    body = client.get(STATE).json()
    assert body["phase"] == "upcoming"
    assert body["cycle"]["cycle_id"] == "2027-Q2"
    assert body["ledger"]["latest"]["cycle_id"] == "2027-Q1"
    assert body["ledger"]["latest"]["amount_cents"] == 120_000
    assert body["ledger"]["latest"]["status"] == "completed"


def test_state_my_vote(client, env):
    seed(env, make_cycle())
    seed_vote(env, USER, "women-cancer")
    body = client.get(STATE).json()
    assert body["phase"] == "voting_open"
    assert body["my_vote"] == {
        "cause_id": "women-cancer",
        "created_at": _iso(DURING - SECOND),
    }


def test_state_my_vote_is_only_mine(client, env):
    seed(env, make_cycle())
    seed_vote(env, "someone-else", "women-cancer")
    assert client.get(STATE).json()["my_vote"] is None


def test_state_not_eligible(client, env):
    seed(env, make_cycle())
    env["entitlement"].entitled = False
    body = client.get(STATE).json()
    assert body["phase"] == "voting_open"
    assert body["eligible_to_vote"] is False


# ── ledger history (pledge-1.1) ─────────────────────────────────────────────

Q1_SENT_AT = "2027-02-10T17:00:00Z"


def _quarter(cycle_id: str, label: str, opens: str, closes: str, **kw: Any):
    return make_cycle(
        cycle_id, label=label, vote_opens_at=opens, vote_closes_at=closes, **kw
    )


def _year_of_cycles(prefix: str = "") -> list:
    q4 = _quarter(
        f"{prefix}2026-Q4",
        "Q4 2026",
        "2026-10-01T04:00:00Z",
        "2026-10-22T04:00:00Z",
        results_published_at="2026-10-23T00:00:00Z",
        winner_cause_id="mental-health",
        donation_amount_cents=60_000,
        donation_status="completed",
    )
    q1 = published(
        f"{prefix}2027-Q1",
        donation_amount_cents=120_000,
        donation_status="completed",
        donation_sent_at=Q1_SENT_AT,
        donation_receipt_status="received",
    )
    q2 = _quarter(
        f"{prefix}2027-Q2", "Q2 2027", "2027-04-01T04:00:00Z", "2027-04-22T04:00:00Z"
    )
    return [q4, q1, q2]


def test_completed_donation_entry_carries_sent_at_and_receipt(client, env):
    seed(
        env,
        published(
            donation_amount_cents=120_000,
            donation_status="completed",
            donation_sent_at=Q1_SENT_AT,
            donation_receipt_status="received",
        ),
    )
    env["clock"].now = CLOSES + timedelta(days=30)
    latest = client.get(STATE).json()["ledger"]["latest"]
    assert set(latest) == ENTRY_KEYS
    assert latest["status"] == "completed"
    assert latest["amount_cents"] == 120_000
    assert latest["sent_at"] == Q1_SENT_AT
    assert latest["receipt_status"] == "received"


def test_pending_donation_entry_hides_amount_and_sent_at(client, env):
    seed(
        env,
        published(
            donation_amount_cents=60_000,
            donation_status="pending",
            donation_receipt_status="pending",
        ),
    )
    env["clock"].now = CLOSES + timedelta(days=1)
    latest = client.get(STATE).json()["ledger"]["latest"]
    assert latest["amount_cents"] is None
    assert latest["sent_at"] is None
    assert latest["receipt_status"] == "pending"


def test_history_is_every_published_cycle_newest_first(client, env):
    seed(env, *_year_of_cycles())
    env["clock"].now = datetime(2027, 4, 10, tzinfo=timezone.utc)
    body = client.get(STATE).json()
    assert body["phase"] == "voting_open"
    assert body["cycle"]["cycle_id"] == "2027-Q2"
    history = body["ledger"]["history"]
    assert [e["cycle_id"] for e in history] == ["2027-Q1", "2026-Q4"]
    assert all(set(e) == ENTRY_KEYS for e in history)
    assert body["ledger"]["latest"] == history[0]
    assert history[0]["sent_at"] == Q1_SENT_AT
    assert history[1]["sent_at"] is None  # completed before B3: no date on file
    assert body["ledger"]["total_donated_cents"] == 180_000


def test_history_excludes_unpublished_cycles(client, env):
    seed(env, make_cycle())
    env["clock"].now = CLOSES + timedelta(hours=1)
    ledger = client.get(STATE).json()["ledger"]
    assert ledger["history"] == []
    assert ledger["latest"] is None


def test_history_never_shows_test_cycles_to_real_users(client, env):
    seed(env, *_year_of_cycles(), *_year_of_cycles("test-"))
    env["clock"].now = datetime(2027, 4, 10, tzinfo=timezone.utc)
    history = client.get(STATE).json()["ledger"]["history"]
    assert [e["cycle_id"] for e in history] == ["2027-Q1", "2026-Q4"]


def test_history_for_real_users_is_empty_with_only_test_cycles(client, env):
    seed(env, *_year_of_cycles("test-"))
    env["clock"].now = datetime(2027, 4, 10, tzinfo=timezone.utc)
    ledger = client.get(STATE).json()["ledger"]
    assert ledger == {"total_donated_cents": 0, "latest": None, "history": []}


def test_testers_get_test_history_while_no_real_cycle_exists(client, env):
    env["user"].id = TESTER
    seed(env, *_year_of_cycles("test-"))
    env["clock"].now = datetime(2027, 4, 10, tzinfo=timezone.utc)
    history = client.get(STATE).json()["ledger"]["history"]
    assert [e["cycle_id"] for e in history] == ["test-2027-Q1", "test-2026-Q4"]


def test_testers_get_real_history_once_a_real_cycle_exists(client, env):
    env["user"].id = TESTER
    seed(env, *_year_of_cycles(), *_year_of_cycles("test-"))
    env["clock"].now = datetime(2027, 4, 10, tzinfo=timezone.utc)
    history = client.get(STATE).json()["ledger"]["history"]
    assert [e["cycle_id"] for e in history] == ["2027-Q1", "2026-Q4"]


# ── test cycles ─────────────────────────────────────────────────────────────


def test_real_users_never_see_test_cycles(client, env):
    seed(env, make_cycle("test-2027-Q1"))
    body = client.get(STATE).json()
    assert body["phase"] == "no_cycle"
    assert body["cycle"] is None


def test_testers_see_a_test_cycle_while_no_real_cycle_exists(client, env):
    env["user"].id = TESTER
    seed(env, make_cycle("test-2027-Q1"))
    body = client.get(STATE).json()
    assert body["phase"] == "voting_open"
    assert body["cycle"]["cycle_id"] == "test-2027-Q1"


def test_testers_see_the_real_cycle_once_one_exists(client, env):
    env["user"].id = TESTER
    seed(env, make_cycle("test-2027-Q1"), make_cycle("2027-Q1"))
    assert client.get(STATE).json()["cycle"]["cycle_id"] == "2027-Q1"


def test_tester_can_vote_in_a_test_cycle(client, env):
    env["user"].id = TESTER
    seed(env, make_cycle("test-2027-Q1"), make_cycle("2027-Q1"))
    r = vote(client, cycle_id="test-2027-Q1")
    assert r.status_code == 201


def test_real_user_cannot_vote_in_a_test_cycle(client, env):
    seed(env, make_cycle("test-2027-Q1"))
    r = vote(client, cycle_id="test-2027-Q1")
    assert r.status_code == 404
    assert r.json()["error"] == "cycle_not_found"


# ── POST votes ──────────────────────────────────────────────────────────────


def test_vote_created(client, env):
    seed(env, make_cycle())
    r = vote(client, headers={"Idempotency-Key": "k-1"})
    assert r.status_code == 201
    assert r.json() == {
        "vote": {"cause_id": "mental-health", "created_at": _iso(DURING)},
        "created": True,
    }
    stored = asyncio.run(env["votes"].get("2027-Q1", USER))
    assert stored is not None and stored.cause_id == "mental-health"


def test_vote_replay_same_cause_is_200_with_original_vote(client, env):
    seed(env, make_cycle())
    first = vote(client).json()
    env["clock"].now = DURING + timedelta(minutes=5)
    r = vote(client)
    assert r.status_code == 200
    assert r.json() == {"vote": first["vote"], "created": False}


def test_vote_different_cause_is_409_already_voted(client, env):
    seed(env, make_cycle())
    first = vote(client).json()
    r = vote(client, "women-cancer")
    assert r.status_code == 409
    body = r.json()
    assert body["error"] == "already_voted"
    assert isinstance(body["message"], str)
    assert body["my_vote"] == first["vote"]
    stored = asyncio.run(env["votes"].get("2027-Q1", USER))
    assert stored.cause_id == "mental-health"


def test_vote_before_open_is_409_voting_not_open(client, env):
    seed(env, make_cycle())
    env["clock"].now = OPENS - SECOND
    r = vote(client)
    assert r.status_code == 409
    assert r.json()["error"] == "voting_not_open"


def test_vote_at_open_is_accepted(client, env):
    seed(env, make_cycle())
    env["clock"].now = OPENS
    assert vote(client).status_code == 201


@pytest.mark.parametrize("after", [timedelta(0), timedelta(days=3)])
def test_vote_at_or_after_close_is_409_voting_closed(client, env, after):
    seed(env, make_cycle())
    env["clock"].now = CLOSES + after
    r = vote(client)
    assert r.status_code == 409
    assert r.json()["error"] == "voting_closed"
    assert asyncio.run(env["votes"].get("2027-Q1", USER)) is None


def test_vote_after_results_is_409_voting_closed(client, env):
    seed(env, published())
    env["clock"].now = CLOSES + timedelta(days=1)
    assert vote(client).json()["error"] == "voting_closed"


def test_vote_not_eligible_is_403(client, env):
    seed(env, make_cycle())
    env["entitlement"].entitled = False
    r = vote(client)
    assert r.status_code == 403
    body = r.json()
    assert body["error"] == "not_eligible"
    assert "subscription_required" not in r.text
    assert asyncio.run(env["votes"].get("2027-Q1", USER)) is None


def test_vote_unknown_cycle_is_404(client, env):
    r = vote(client, cycle_id="2030-Q1")
    assert r.status_code == 404
    assert r.json()["error"] == "cycle_not_found"


def test_vote_oversized_cycle_id_is_404(client, env):
    assert vote(client, cycle_id="x" * 300).status_code == 404


@pytest.mark.parametrize("cause", ["education", "", None, 7, "MENTAL-HEALTH"])
def test_vote_for_a_non_candidate_is_422_invalid_cause(client, env, cause):
    seed(env, make_cycle())
    r = vote(client, cause)
    assert r.status_code == 422
    assert r.json()["error"] == "invalid_cause"


@pytest.mark.parametrize("payload", [{}, None])
def test_vote_without_cause_is_422_invalid_cause(client, env, payload):
    seed(env, make_cycle())
    r = client.post(_votes_path(), json=payload)
    assert r.status_code == 422
    assert r.json()["error"] == "invalid_cause"


def test_idempotency_key_is_accepted_but_not_required(client, env):
    seed(env, make_cycle())
    assert vote(client).status_code == 201


def test_concurrent_second_write_loses_to_the_conditional_put(client, env):
    """Two submits race past the window checks; the conditional put lets only
    one row exist, and the loser is answered from the stored row."""
    seed(env, make_cycle())
    seed_vote(env, USER, "women-cancer")  # the racing request that won
    r = vote(client, "women-cancer")
    assert r.status_code == 200
    assert r.json()["created"] is False


# ── flag and erasure ────────────────────────────────────────────────────────


@pytest.fixture
def flag_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Production before PROD_MIRROR_PLEDGE_ENABLED is set: the switch is
    off and the caller is not on the tester allowlist."""
    monkeypatch.setattr(ff, "MIRROR_PLEDGE_ENABLED", False)


@pytest.mark.parametrize("method,path", [("GET", STATE), ("POST", _votes_path())])
def test_flag_off_is_403_feature_disabled(client, env, flag_off, method, path):
    seed(env, make_cycle())
    r = client.request(method, path, json={"cause_id": "mental-health"})
    assert r.status_code == 403
    body = r.json()
    assert body["error"] == "feature_disabled"
    assert isinstance(body["message"], str)
    assert asyncio.run(env["votes"].get("2027-Q1", USER)) is None


def test_flag_off_still_403_for_a_malformed_vote(client, env, flag_off):
    r = client.post(_votes_path(), json={})
    assert r.status_code == 403


def test_flag_off_but_allowlisted_tester_gets_through(client, env, flag_off):
    env["user"].id = TESTER
    assert client.get(STATE).status_code == 200


@pytest.mark.parametrize("raw", [None, "", "false"])
def test_production_with_the_repo_variable_unset_is_403(client, env, monkeypatch, raw):
    """ci.yml passes ``${{ vars.PROD_MIRROR_PLEDGE_ENABLED }}`` (empty when
    the variable is unset) and serverless.yml defaults it to 'false'. Each of
    those values, parsed the way feature_flags parses it at cold start, keeps
    the routes closed to a real (non-allowlisted) user."""
    import importlib

    if raw is None:
        monkeypatch.delenv("MIRROR_PLEDGE_ENABLED", raising=False)
    else:
        monkeypatch.setenv("MIRROR_PLEDGE_ENABLED", raw)
    try:
        importlib.reload(ff)
        assert ff.MIRROR_PLEDGE_ENABLED is False
        seed(env, make_cycle())
        assert client.get(STATE).status_code == 403
        assert vote(client).status_code == 403
    finally:
        monkeypatch.delenv("MIRROR_PLEDGE_ENABLED", raising=False)
        importlib.reload(ff)


@pytest.fixture
def erased(monkeypatch: pytest.MonkeyPatch, env) -> Optional[FakeTable]:
    table = FakeTable(["user_id", "sk"])
    table._items[(USER, "~erased")] = {"user_id": USER, "sk": "~erased"}
    monkeypatch.setenv("DYNAMODB_PATTERN_OBSERVATIONS_TABLE", "obs-gate")
    session = FakeAioSession({"obs-gate": table})
    monkeypatch.setattr(
        erasure_gate, "_marker_repo", lambda: PatternObservationRepo(session=session)
    )
    monkeypatch.setattr(erasure_gate, "is_account_erased", real_is_account_erased)
    return table


@pytest.mark.parametrize("method,path", [("GET", STATE), ("POST", _votes_path())])
def test_erased_account_is_401(client, env, erased, method, path):
    seed(env, make_cycle())
    r = client.request(method, path, json={"cause_id": "mental-health"})
    assert r.status_code == 401
    assert asyncio.run(env["votes"].get("2027-Q1", USER)) is None


# ── eligibility wiring (pledge-1.1) ─────────────────────────────────────────


def test_routes_decide_eligibility_by_paid_membership_not_echo_vault():
    from src.app.core import entitlements

    service = get_pledge_service()
    assert service._is_eligible is entitlements.is_paid_member
    assert service._is_eligible is not entitlements.is_entitled


def test_not_eligible_message_names_paid_membership(client, env):
    seed(env, make_cycle())
    env["entitlement"].entitled = False
    body = vote(client).json()
    assert body["error"] == "not_eligible"
    assert "paid" in body["message"].lower()
    assert "trial" not in body["message"].lower()
