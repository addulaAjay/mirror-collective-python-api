"""PledgeVoteRepo (Mirror Pledge V2, B1).

PK ``cycle_id``, SK ``user_id``: one vote per user per cycle, enforced by a
conditional PutItem — no transaction, no live tally. A retry returns the
stored vote with ``created=False`` so the route (B2) can answer 200 for the
same cause and 409 for a different one. Tallies are computed at close from a
strongly consistent query over the cycle's partition.
"""

from __future__ import annotations

from typing import Any, Dict

import pytest
from botocore.exceptions import ClientError

from src.app.core.exceptions import InternalServerError
from src.app.models.pledge import PledgeVote
from src.app.repositories.pledge_vote_repo import PledgeVoteRepo
from tests._fakes.fake_dynamodb import FakeAioSession, FakeTable

pytestmark = pytest.mark.asyncio

TABLE_NAME = "pledge-votes-test"


def _vote(user_id="u1", cause_id="mental-health", cycle_id="2027-Q1") -> PledgeVote:
    return PledgeVote(
        cycle_id=cycle_id,
        user_id=user_id,
        cause_id=cause_id,
        created_at="2027-01-02T10:00:00Z",
    )


@pytest.fixture
def table() -> FakeTable:
    return FakeTable(primary_key=["cycle_id", "user_id"], page_size=2)


@pytest.fixture
def repo(table, monkeypatch) -> PledgeVoteRepo:
    monkeypatch.setenv("DYNAMODB_PLEDGE_VOTES_TABLE", TABLE_NAME)
    return PledgeVoteRepo(session=FakeAioSession({TABLE_NAME: table}))


class TestModel:
    def test_round_trips(self):
        vote = _vote()
        assert PledgeVote.from_dynamodb_item(vote.to_dynamodb_item()) == vote

    @pytest.mark.parametrize("field", ["cycle_id", "user_id", "cause_id"])
    def test_requires_ids(self, field):
        kwargs: Dict[str, Any] = dict(
            cycle_id="c", user_id="u", cause_id="x", created_at="t"
        )
        kwargs[field] = ""
        with pytest.raises(ValueError):
            PledgeVote(**kwargs)


async def test_first_vote_is_created(repo):
    stored, created = await repo.put_if_absent(_vote())
    assert created is True
    assert stored == _vote()
    assert await repo.get("2027-Q1", "u1") == _vote()


async def test_second_vote_returns_the_existing_one_unchanged(repo):
    await repo.put_if_absent(_vote(cause_id="mental-health"))

    stored, created = await repo.put_if_absent(_vote(cause_id="women-cancer"))

    assert created is False
    assert stored.cause_id == "mental-health"
    assert (await repo.get("2027-Q1", "u1")).cause_id == "mental-health"


async def test_same_user_can_vote_in_another_cycle(repo):
    await repo.put_if_absent(_vote(cycle_id="2027-Q1"))
    _, created = await repo.put_if_absent(_vote(cycle_id="2027-Q2"))
    assert created is True


class _FailingTable(FakeTable):
    """put_item always raises ``error``; records the calls."""

    def __init__(self, error: ClientError):
        super().__init__(primary_key=["cycle_id", "user_id"])
        self.error = error
        self.put_kwargs: Dict[str, Any] = {}
        self.gets = 0

    async def put_item(self, **kwargs: Any) -> Dict[str, Any]:
        self.put_kwargs = kwargs
        raise self.error

    async def get_item(self, **kwargs: Any) -> Dict[str, Any]:
        self.gets += 1
        return {}


def _client_error(code: str, **extra: Any) -> ClientError:
    response: Any = {"Error": {"Code": code, "Message": "x"}, **extra}
    return ClientError(response, "PutItem")


async def test_existing_vote_from_the_condition_failure_is_used(monkeypatch):
    # Real DynamoDB returns the stored item on the failed condition when
    # ReturnValuesOnConditionCheckFailure=ALL_OLD, saving a read.
    monkeypatch.setenv("DYNAMODB_PLEDGE_VOTES_TABLE", TABLE_NAME)
    table = _FailingTable(
        _client_error(
            "ConditionalCheckFailedException",
            Item={
                "cycle_id": {"S": "2027-Q1"},
                "user_id": {"S": "u1"},
                "cause_id": {"S": "women-cancer"},
                "created_at": {"S": "2027-01-01T00:00:00Z"},
            },
        )
    )
    repo = PledgeVoteRepo(session=FakeAioSession({TABLE_NAME: table}))

    stored, created = await repo.put_if_absent(_vote())

    assert created is False
    assert stored.cause_id == "women-cancer"
    assert table.gets == 0
    assert table.put_kwargs["ReturnValuesOnConditionCheckFailure"] == "ALL_OLD"


async def test_vanished_existing_vote_is_an_error(monkeypatch):
    # Condition failed, but the row is gone by the time it is read back
    # (erased in between): surface it rather than claim a vote exists.
    monkeypatch.setenv("DYNAMODB_PLEDGE_VOTES_TABLE", TABLE_NAME)
    table = _FailingTable(_client_error("ConditionalCheckFailedException"))
    repo = PledgeVoteRepo(session=FakeAioSession({TABLE_NAME: table}))
    with pytest.raises(InternalServerError):
        await repo.put_if_absent(_vote())
    assert table.gets == 1


async def test_other_dynamodb_errors_surface(monkeypatch):
    monkeypatch.setenv("DYNAMODB_PLEDGE_VOTES_TABLE", TABLE_NAME)
    table = _FailingTable(_client_error("ProvisionedThroughputExceededException"))
    repo = PledgeVoteRepo(session=FakeAioSession({TABLE_NAME: table}))
    with pytest.raises(InternalServerError):
        await repo.put_if_absent(_vote())


async def test_get_is_strongly_consistent(repo, table):
    await repo.put_if_absent(_vote())
    await repo.get("2027-Q1", "u1")
    assert table.read_calls[-1] == ("get_item", {"ConsistentRead": True})


async def test_get_missing_vote(repo):
    assert await repo.get("2027-Q1", "nobody") is None


async def test_list_for_cycle_is_consistent_and_paginates(repo, table):
    for i in range(5):
        await repo.put_if_absent(_vote(user_id=f"u{i}"))
    await repo.put_if_absent(_vote(user_id="u9", cycle_id="2027-Q2"))

    votes = await repo.list_for_cycle("2027-Q1")

    assert sorted(v.user_id for v in votes) == [f"u{i}" for i in range(5)]
    queries = [kw for name, kw in table.read_calls if name == "query"]
    assert len(queries) == 3  # page_size=2 → three pages
    assert all(q.get("ConsistentRead") is True for q in queries)


async def test_delete_for_user_across_cycles(repo, table):
    await repo.put_if_absent(_vote(cycle_id="2027-Q1"))
    await repo.put_if_absent(_vote(cycle_id="2027-Q2"))
    await repo.put_if_absent(_vote(user_id="u2", cycle_id="2027-Q1"))

    removed = await repo.delete_for_user("u1", ["2027-Q1", "2027-Q2", "2027-Q3"])

    assert removed == 2
    assert await repo.get("2027-Q1", "u1") is None
    assert await repo.get("2027-Q2", "u1") is None
    assert await repo.get("2027-Q1", "u2") is not None
    # Idempotent: a retry finds nothing.
    assert await repo.delete_for_user("u1", ["2027-Q1", "2027-Q2"]) == 0


async def test_delete_for_user_with_no_cycles(repo):
    assert await repo.delete_for_user("u1", []) == 0
