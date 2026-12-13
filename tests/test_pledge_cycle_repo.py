"""PledgeCycleRepo and the PledgeCycle model (Mirror Pledge V2, B1).

One row per quarterly cycle, PK ``cycle_id``. Candidates are a snapshot
(cause_id + partner + agreement ref); tallies and the winner are written only
when results are published, and never change afterwards. ``test-`` cycles
exist for production smoke tests and are invisible to real queries.
"""

from __future__ import annotations

from typing import Any, Dict

import pytest

from src.app.models.pledge import PledgeCandidate, PledgeCycle
from src.app.repositories.pledge_cycle_repo import (
    PledgeCycleExistsError,
    PledgeCycleNotFoundError,
    PledgeCycleRepo,
    PledgeCycleUpdateRejected,
)
from tests._fakes.fake_dynamodb import FakeAioSession, FakeTable

pytestmark = pytest.mark.asyncio

TABLE_NAME = "pledge-cycles-test"


def _candidates():
    return (
        PledgeCandidate("mental-health", "Partner A", "agr-001"),
        PledgeCandidate("animal-welfare", "Partner B", "agr-002"),
        PledgeCandidate("women-cancer", "Partner C", "agr-003"),
    )


def _cycle(cycle_id: str = "2027-Q1", **overrides) -> PledgeCycle:
    fields = dict(
        cycle_id=cycle_id,
        label="Q1 2027",
        vote_opens_at="2027-01-01T00:00:00Z",
        vote_closes_at="2027-01-22T00:00:00Z",
        candidates=_candidates(),
    )
    fields.update(overrides)
    return PledgeCycle(**fields)


@pytest.fixture
def table() -> FakeTable:
    return FakeTable(primary_key=["cycle_id"])


@pytest.fixture
def repo(table, monkeypatch) -> PledgeCycleRepo:
    monkeypatch.setenv("DYNAMODB_PLEDGE_CYCLES_TABLE", TABLE_NAME)
    return PledgeCycleRepo(session=FakeAioSession({TABLE_NAME: table}))


# ── model ────────────────────────────────────────────────────────────────


class TestModel:
    def test_round_trips_through_a_dynamodb_item(self):
        cycle = _cycle(
            winner_cause_id="mental-health",
            tallies={"mental-health": 3, "animal-welfare": 1, "women-cancer": 0},
            results_published_at="2027-01-22T01:00:00Z",
            donation_amount_cents=120000,
            donation_status="completed",
        )
        assert PledgeCycle.from_dynamodb_item(cycle.to_dynamodb_item()) == cycle

    def test_nullable_fields_are_not_stored(self):
        item = _cycle().to_dynamodb_item()
        for absent in (
            "results_published_at",
            "winner_cause_id",
            "tallies",
            "donation_amount_cents",
            "donation_status",
        ):
            assert absent not in item

    def test_test_prefix_marks_the_cycle_as_test(self):
        assert _cycle("test-smoke-1").is_test is True
        assert _cycle().is_test is False

    def test_a_test_cycle_must_use_the_test_prefix(self):
        with pytest.raises(ValueError):
            _cycle("2027-Q1", is_test=True)

    def test_real_ids_cannot_be_flagged_away_from_test(self):
        with pytest.raises(ValueError):
            _cycle("test-x", is_test=False)

    @pytest.mark.parametrize(
        "overrides",
        [
            {"cycle_id": ""},
            {"vote_closes_at": "2026-12-31T00:00:00Z"},  # closes before it opens
            {"donation_status": "sent"},
            {"donation_amount_cents": -1},
            {"winner_cause_id": "education"},  # not a candidate
            {"candidates": ()},
            {
                "candidates": (
                    PledgeCandidate("education", "P", "agr-1"),
                    PledgeCandidate("education", "Q", "agr-2"),
                )
            },
        ],
    )
    def test_rejects_invalid_cycles(self, overrides):
        with pytest.raises(ValueError):
            _cycle(**overrides)

    @pytest.mark.parametrize(
        "cause_id,partner,agreement",
        [
            ("education", "P", ""),  # no partner agreement, no ballot
            ("education", "", "agr-1"),
            ("Education", "P", "agr-1"),
        ],
    )
    def test_rejects_invalid_candidates(self, cause_id, partner, agreement):
        with pytest.raises(ValueError):
            PledgeCandidate(cause_id, partner, agreement)


# ── repo ─────────────────────────────────────────────────────────────────


async def test_get_missing_returns_none(repo):
    assert await repo.get("2027-Q1") is None


async def test_create_then_get(repo):
    created = await repo.create(_cycle())
    assert await repo.get("2027-Q1") == created


async def test_create_refuses_to_overwrite(repo):
    await repo.create(_cycle())
    with pytest.raises(PledgeCycleExistsError):
        await repo.create(_cycle(label="other"))
    assert (await repo.get("2027-Q1")).label == "Q1 2027"


async def test_put_upserts(repo):
    await repo.put(_cycle())
    await repo.put(_cycle(label="Quarter 1"))
    assert (await repo.get("2027-Q1")).label == "Quarter 1"


async def test_list_hides_test_cycles_and_sorts_by_open(repo):
    await repo.put(
        _cycle(
            "2027-Q2",
            vote_opens_at="2027-04-01T00:00:00Z",
            vote_closes_at="2027-04-22T00:00:00Z",
        )
    )
    await repo.put(_cycle("2027-Q1"))
    await repo.put(_cycle("test-smoke"))

    assert [c.cycle_id for c in await repo.list_cycles()] == ["2027-Q1", "2027-Q2"]


async def test_list_hides_rows_flagged_test_even_without_prefix(repo, table):
    # Defence in depth against a hand-edited row.
    item = _cycle("2027-Q3").to_dynamodb_item()
    item["is_test"] = True
    await table.put_item(Item=item)
    assert await repo.list_cycles() == []


async def test_list_can_include_test_cycles(repo):
    await repo.put(_cycle("2027-Q1"))
    await repo.put(_cycle("test-smoke"))
    ids = {c.cycle_id for c in await repo.list_cycles(include_test=True)}
    assert ids == {"2027-Q1", "test-smoke"}


async def test_list_cycle_ids_includes_test_and_malformed_rows(repo, table):
    await repo.put(_cycle("2027-Q1"))
    await repo.put(_cycle("test-smoke"))
    await table.put_item(Item={"cycle_id": "2027-Q9"})  # hand-written, invalid
    assert await repo.list_cycle_ids() == ["2027-Q1", "2027-Q9", "test-smoke"]


async def test_publish_results_writes_winner_and_tallies(repo):
    await repo.create(_cycle())
    tallies = {"mental-health": 5, "animal-welfare": 2, "women-cancer": 2}

    out = await repo.publish_results(
        "2027-Q1", "mental-health", tallies, "2027-01-22T01:00:00Z"
    )

    assert out.winner_cause_id == "mental-health"
    assert out.tallies == tallies
    assert out.results_published_at == "2027-01-22T01:00:00Z"
    assert await repo.get("2027-Q1") == out


async def test_results_cannot_be_published_twice(repo):
    await repo.create(_cycle())
    await repo.publish_results(
        "2027-Q1", "mental-health", {"mental-health": 1}, "2027-01-22T01:00:00Z"
    )
    with pytest.raises(PledgeCycleUpdateRejected):
        await repo.publish_results(
            "2027-Q1", "women-cancer", {"women-cancer": 9}, "2027-01-23T00:00:00Z"
        )
    assert (await repo.get("2027-Q1")).winner_cause_id == "mental-health"


async def test_publish_rejects_a_winner_that_is_not_a_candidate(repo):
    await repo.create(_cycle())
    with pytest.raises(ValueError):
        await repo.publish_results("2027-Q1", "education", {}, "2027-01-22T01:00:00Z")


async def test_publish_rejects_tallies_for_unknown_causes(repo):
    await repo.create(_cycle())
    with pytest.raises(ValueError):
        await repo.publish_results(
            "2027-Q1", "mental-health", {"education": 1}, "2027-01-22T01:00:00Z"
        )


async def test_publish_on_a_missing_cycle(repo):
    with pytest.raises(PledgeCycleNotFoundError):
        await repo.publish_results("nope", "mental-health", {}, "2027-01-22T01:00:00Z")


async def test_donation_is_recorded_after_results(repo):
    await repo.create(_cycle())
    await repo.publish_results(
        "2027-Q1", "mental-health", {"mental-health": 1}, "2027-01-22T01:00:00Z"
    )

    pending = await repo.update_donation("2027-Q1", 120000, "pending")
    assert (pending.donation_amount_cents, pending.donation_status) == (
        120000,
        "pending",
    )
    done = await repo.update_donation("2027-Q1", 120000, "completed")
    assert (await repo.get("2027-Q1")).donation_status == "completed"
    assert done.donation_status == "completed"


async def test_donation_needs_published_results(repo):
    await repo.create(_cycle())
    with pytest.raises(PledgeCycleUpdateRejected):
        await repo.update_donation("2027-Q1", 100, "pending")


@pytest.mark.parametrize("amount,status", [(-1, "pending"), (1, "sent"), (1, None)])
async def test_donation_validates_input(repo, amount, status):
    with pytest.raises(ValueError):
        await repo.update_donation("2027-Q1", amount, status)


# ── pledge-1.1: date sent and receipt status (B3) ──────────────────────────

SENT_AT = "2027-02-10T17:00:00Z"


def _donated(**overrides: Any) -> PledgeCycle:
    fields: Dict[str, Any] = dict(
        winner_cause_id="mental-health",
        tallies={"mental-health": 3},
        results_published_at="2027-01-22T01:00:00Z",
        donation_amount_cents=120000,
        donation_status="completed",
    )
    fields.update(overrides)
    return _cycle(**fields)


class TestDonationRecord:
    def test_sent_at_and_receipt_round_trip(self):
        cycle = _donated(donation_sent_at=SENT_AT, donation_receipt_status="received")
        item = cycle.to_dynamodb_item()
        assert item["donation_sent_at"] == SENT_AT
        assert item["donation_receipt_status"] == "received"
        assert PledgeCycle.from_dynamodb_item(item) == cycle

    def test_rows_written_before_b3_still_read(self):
        # Live rows carry neither attribute; they must parse unchanged.
        item = _donated().to_dynamodb_item()
        assert "donation_sent_at" not in item
        assert "donation_receipt_status" not in item
        cycle = PledgeCycle.from_dynamodb_item(item)
        assert cycle.donation_sent_at is None
        assert cycle.donation_receipt_status is None

    @pytest.mark.parametrize("receipt", ["pending", "received"])
    def test_receipt_status_values(self, receipt):
        assert _donated(donation_receipt_status=receipt).donation_receipt_status == (
            receipt
        )

    def test_receipt_allowed_on_a_pending_donation(self):
        cycle = _donated(donation_status="pending", donation_receipt_status="pending")
        assert cycle.donation_receipt_status == "pending"

    @pytest.mark.parametrize(
        "overrides",
        [
            # sent_at only once the donation is completed
            {"donation_status": "pending", "donation_sent_at": SENT_AT},
            {
                "donation_amount_cents": None,
                "donation_status": None,
                "donation_sent_at": SENT_AT,
            },
            # receipt status only once a donation exists
            {
                "donation_amount_cents": None,
                "donation_status": None,
                "donation_receipt_status": "pending",
            },
            {"donation_receipt_status": "sent"},
            {"donation_receipt_status": ""},
            {"donation_sent_at": "2027-02-10 12:00"},  # no UTC offset
            {"donation_sent_at": "not a date"},
            {"donation_sent_at": ""},
        ],
    )
    def test_rejects_invalid_donation_records(self, overrides):
        with pytest.raises(ValueError):
            _donated(**overrides)


async def _published(repo) -> None:
    await repo.create(_cycle())
    await repo.publish_results(
        "2027-Q1", "mental-health", {"mental-health": 1}, "2027-01-22T01:00:00Z"
    )


async def test_donation_records_sent_at_and_receipt(repo):
    await _published(repo)
    done = await repo.update_donation(
        "2027-Q1",
        120000,
        "completed",
        sent_at=SENT_AT,
        receipt_status="received",
    )
    assert done.donation_sent_at == SENT_AT
    assert done.donation_receipt_status == "received"
    stored = await repo.get("2027-Q1")
    assert (stored.donation_sent_at, stored.donation_receipt_status) == (
        SENT_AT,
        "received",
    )


async def test_donation_update_without_them_removes_them(repo):
    # The repo writes the whole donation record; absent values are removed,
    # never left behind contradicting the new status.
    await _published(repo)
    await repo.update_donation(
        "2027-Q1", 120000, "completed", sent_at=SENT_AT, receipt_status="received"
    )
    back = await repo.update_donation("2027-Q1", 120000, "pending")
    assert back.donation_sent_at is None
    assert back.donation_receipt_status is None
    item = await repo.get("2027-Q1")
    assert item.donation_sent_at is None


@pytest.mark.parametrize(
    "status,sent_at,receipt",
    [
        ("pending", SENT_AT, None),
        ("completed", "yesterday", None),
        ("completed", SENT_AT, "lost"),
    ],
)
async def test_donation_update_validates_sent_at_and_receipt(
    repo, status, sent_at, receipt
):
    await _published(repo)
    with pytest.raises(ValueError):
        await repo.update_donation(
            "2027-Q1", 1, status, sent_at=sent_at, receipt_status=receipt
        )
