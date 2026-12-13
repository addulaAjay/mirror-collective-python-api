"""Mirror Pledge phase derivation and cycle selection (pledge-1.0, B2).

Phase is derived at read time from the cycle's timestamps against the
server clock (UTC); there is no stored status and no cron.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict

import pytest

from src.app.models.pledge import PledgeCandidate, PledgeCycle
from src.app.services.pledge.phase import (
    derive_phase,
    latest_cycle,
    parse_utc,
    published_newest_first,
    visible_cycles,
    vote_window_error,
)

OPENS = "2027-01-01T05:00:00Z"
CLOSES = "2027-01-22T05:00:00Z"
T_OPENS = datetime(2027, 1, 1, 5, 0, tzinfo=timezone.utc)
T_CLOSES = datetime(2027, 1, 22, 5, 0, tzinfo=timezone.utc)
SECOND = timedelta(seconds=1)


def _cycle(cycle_id: str = "2027-Q1", **overrides: Any) -> PledgeCycle:
    fields: Dict[str, Any] = dict(
        cycle_id=cycle_id,
        label="Q1 2027",
        vote_opens_at=OPENS,
        vote_closes_at=CLOSES,
        candidates=(
            PledgeCandidate("mental-health", "Partner A", "agr-1"),
            PledgeCandidate("animal-welfare", "Partner B", "agr-2"),
            PledgeCandidate("women-cancer", "Partner C", "agr-3"),
        ),
    )
    fields.update(overrides)
    return PledgeCycle(**fields)


def test_parse_utc_accepts_z_and_fractional_seconds():
    assert parse_utc("2027-01-01T05:00:00Z") == T_OPENS
    assert parse_utc("2027-01-01T05:00:00.500000Z") == T_OPENS + timedelta(
        microseconds=500000
    )
    assert parse_utc("2027-01-01T00:00:00-05:00") == T_OPENS


def test_parse_utc_rejects_naive_timestamps():
    with pytest.raises(ValueError):
        parse_utc("2027-01-01T05:00:00")


def test_no_cycle():
    assert derive_phase(None, T_OPENS) == "no_cycle"


@pytest.mark.parametrize(
    "now,phase",
    [
        (T_OPENS - SECOND, "upcoming"),
        (T_OPENS, "voting_open"),  # opens is inclusive
        (T_CLOSES - SECOND, "voting_open"),
        (T_CLOSES, "voting_closed"),  # closes is exclusive
        (T_CLOSES + timedelta(days=30), "voting_closed"),
    ],
)
def test_phase_boundaries(now, phase):
    assert derive_phase(_cycle(), now) == phase


def test_published_results_win_over_the_clock():
    cycle = _cycle(
        results_published_at="2027-01-23T00:00:00Z", winner_cause_id="mental-health"
    )
    assert derive_phase(cycle, T_CLOSES + timedelta(days=2)) == "results"


def test_fractional_close_is_compared_as_time_not_text():
    # "…05:00:00.5Z" sorts before "…05:00:00Z" as text; it is after it in time.
    cycle = _cycle(vote_closes_at="2027-01-22T05:00:00.500000Z")
    assert derive_phase(cycle, T_CLOSES) == "voting_open"
    assert derive_phase(cycle, T_CLOSES + SECOND) == "voting_closed"


def test_vote_window_errors():
    cycle = _cycle()
    assert vote_window_error(cycle, T_OPENS - SECOND) == "voting_not_open"
    assert vote_window_error(cycle, T_OPENS) is None
    assert vote_window_error(cycle, T_CLOSES) == "voting_closed"
    published = _cycle(
        results_published_at="2027-01-22T06:00:00Z", winner_cause_id="mental-health"
    )
    assert vote_window_error(published, T_OPENS) == "voting_closed"


def test_latest_cycle_is_the_one_that_opens_last():
    q1 = _cycle("2027-Q1")
    q2 = _cycle(
        "2027-Q2",
        label="Q2 2027",
        vote_opens_at="2027-04-01T04:00:00Z",
        vote_closes_at="2027-04-22T04:00:00Z",
    )
    assert latest_cycle([q2, q1]) is q2
    assert latest_cycle([]) is None


def test_real_users_never_see_test_cycles():
    test = _cycle("test-2027-Q1")
    assert visible_cycles([test], is_tester=False) == []


def test_testers_see_test_cycles_only_while_no_real_cycle_exists():
    test = _cycle("test-2027-Q1")
    real = _cycle("2027-Q1")
    assert visible_cycles([test], is_tester=True) == [test]
    assert visible_cycles([test, real], is_tester=True) == [real]
    assert visible_cycles([test, real], is_tester=False) == [real]


def test_published_newest_first_orders_by_open_time_and_skips_unpublished():
    def quarter(cycle_id, opens, closes, published=True):
        extra = (
            {"results_published_at": closes, "winner_cause_id": "mental-health"}
            if published
            else {}
        )
        return _cycle(cycle_id, vote_opens_at=opens, vote_closes_at=closes, **extra)

    q4 = quarter("2026-Q4", "2026-10-01T04:00:00Z", "2026-10-22T04:00:00Z")
    q1 = quarter("2027-Q1", OPENS, CLOSES)
    q2 = quarter("2027-Q2", "2027-04-01T04:00:00Z", "2027-04-22T04:00:00Z", False)
    assert published_newest_first([q1, q2, q4]) == [q1, q4]
    assert published_newest_first([q2]) == []
    assert published_newest_first([]) == []
