"""Pure logic of the Mirror Pledge operator CLI (scripts/pledge_admin.py).

No AWS: tally, tie rule, America/New_York -> UTC conversion, the 2%
donation computation and cycle construction.
"""

from __future__ import annotations

from typing import Any, Dict

import pytest

from scripts.pledge_admin import (
    AdminError,
    build_cycle,
    choose_winner,
    donation_amount,
    local_to_utc_iso,
    parse_args,
    parse_candidate,
    plan_donation,
    tally_votes,
)
from src.app.models.pledge import PledgeCandidate, PledgeCycle, PledgeVote

CANDIDATES = ("mental-health", "animal-welfare", "women-cancer")
CLOSES = "2027-01-22T05:00:00Z"


def _vote(user: str, cause: str, at: str = "2027-01-10T00:00:00Z") -> PledgeVote:
    return PledgeVote(cycle_id="2027-Q1", user_id=user, cause_id=cause, created_at=at)


# ── time zone ───────────────────────────────────────────────────────────────


def test_new_york_winter_is_utc_minus_5():
    assert local_to_utc_iso("2027-01-01 00:00") == "2027-01-01T05:00:00Z"


def test_new_york_summer_is_utc_minus_4():
    assert local_to_utc_iso("2027-07-01T09:30") == "2027-07-01T13:30:00Z"


def test_local_time_must_not_carry_an_offset():
    with pytest.raises(AdminError):
        local_to_utc_iso("2027-01-01T00:00:00Z")
    with pytest.raises(AdminError):
        local_to_utc_iso("not a date")


# ── tally ───────────────────────────────────────────────────────────────────


def test_tally_counts_every_candidate_including_zero():
    votes = [_vote("u1", "mental-health"), _vote("u2", "mental-health")]
    assert tally_votes(votes, CANDIDATES, CLOSES) == {
        "mental-health": 2,
        "animal-welfare": 0,
        "women-cancer": 0,
    }


def test_tally_ignores_votes_at_or_after_close():
    votes = [
        _vote("u1", "mental-health", "2027-01-22T04:59:59.999999Z"),
        _vote("u2", "animal-welfare", "2027-01-22T05:00:00Z"),
        _vote("u3", "animal-welfare", "2027-01-22T05:00:00.500000Z"),
    ]
    assert tally_votes(votes, CANDIDATES, CLOSES)["animal-welfare"] == 0
    assert tally_votes(votes, CANDIDATES, CLOSES)["mental-health"] == 1


def test_tally_ignores_causes_that_are_not_candidates():
    votes = [_vote("u1", "education")]
    assert sum(tally_votes(votes, CANDIDATES, CLOSES).values()) == 0


# ── winner / tie rule ───────────────────────────────────────────────────────


def test_clear_winner():
    assert choose_winner({"a": 3, "b": 1, "c": 0}, None) == "a"


def test_clear_winner_cannot_be_overridden():
    with pytest.raises(AdminError, match="not a tied leader"):
        choose_winner({"a": 3, "b": 1, "c": 0}, "b")


def test_explicit_winner_equal_to_the_leader_is_accepted():
    assert choose_winner({"a": 3, "b": 1, "c": 0}, "a") == "a"


def test_tie_is_refused_without_winner():
    with pytest.raises(AdminError, match="tie"):
        choose_winner({"a": 2, "b": 2, "c": 1}, None)


def test_tie_broken_by_a_tied_leader():
    assert choose_winner({"a": 2, "b": 2, "c": 1}, "b") == "b"


def test_tie_cannot_be_broken_by_a_trailing_cause():
    with pytest.raises(AdminError):
        choose_winner({"a": 2, "b": 2, "c": 1}, "c")


def test_zero_votes_is_refused_even_with_a_winner():
    with pytest.raises(AdminError, match="no votes"):
        choose_winner({"a": 0, "b": 0, "c": 0}, None)
    with pytest.raises(AdminError, match="no votes"):
        choose_winner({"a": 0, "b": 0, "c": 0}, "a")


# ── donation amount ─────────────────────────────────────────────────────────


def test_two_percent_of_revenue():
    amount, explanation = donation_amount(revenue_cents=4_410_000, amount_cents=None)
    assert amount == 88_200
    assert "2%" in explanation and "4410000" in explanation


def test_two_percent_rounds_half_up_to_the_cent():
    assert donation_amount(revenue_cents=125, amount_cents=None)[0] == 3  # 2.5
    assert donation_amount(revenue_cents=124, amount_cents=None)[0] == 2  # 2.48


def test_explicit_amount():
    assert donation_amount(revenue_cents=None, amount_cents=60_000)[0] == 60_000


@pytest.mark.parametrize(
    "revenue,amount", [(None, None), (100, 2), (-1, None), (None, -5)]
)
def test_exactly_one_non_negative_amount_source(revenue, amount):
    with pytest.raises(AdminError):
        donation_amount(revenue_cents=revenue, amount_cents=amount)


# ── cycle construction ──────────────────────────────────────────────────────


def test_parse_candidate():
    c = parse_candidate("mental-health|Partner A|agr-001")
    assert (c.cause_id, c.partner_name, c.partner_agreement_ref) == (
        "mental-health",
        "Partner A",
        "agr-001",
    )


@pytest.mark.parametrize(
    "spec",
    [
        "mental-health|Partner A",  # no agreement ref
        "mental-health|Partner A|",  # empty agreement ref
        "not-a-cause|Partner A|agr-1",  # not in the catalog
    ],
)
def test_parse_candidate_rejects(spec):
    with pytest.raises(AdminError):
        parse_candidate(spec)


def _specs():
    return [
        "mental-health|Partner A|agr-1",
        "animal-welfare|Partner B|agr-2",
        "women-cancer|Partner C|agr-3",
    ]


def test_build_cycle_converts_times_and_needs_three_candidates():
    cycle = build_cycle(
        "2027-Q1", "Q1 2027", "2027-01-01 00:00", "2027-01-22 00:00", _specs(), False
    )
    assert cycle.vote_opens_at == "2027-01-01T05:00:00Z"
    assert cycle.vote_closes_at == "2027-01-22T05:00:00Z"
    assert cycle.is_test is False
    with pytest.raises(AdminError, match="3 candidates"):
        build_cycle(
            "2027-Q1",
            "Q1 2027",
            "2027-01-01 00:00",
            "2027-01-22 00:00",
            _specs()[:2],
            False,
        )


def test_test_flag_and_test_prefix_must_agree():
    cycle = build_cycle(
        "test-2027-Q1",
        "Q1 2027",
        "2027-01-01 00:00",
        "2027-01-22 00:00",
        _specs(),
        True,
    )
    assert cycle.is_test is True
    with pytest.raises(AdminError):
        build_cycle(
            "2027-Q1", "Q1 2027", "2027-01-01 00:00", "2027-01-22 00:00", _specs(), True
        )
    with pytest.raises(AdminError):
        build_cycle(
            "test-x", "Q1 2027", "2027-01-01 00:00", "2027-01-22 00:00", _specs(), False
        )


def test_close_before_open_is_refused():
    with pytest.raises(AdminError):
        build_cycle(
            "2027-Q1",
            "Q1 2027",
            "2027-01-22 00:00",
            "2027-01-01 00:00",
            _specs(),
            False,
        )


def test_cli_is_dry_run_by_default():
    args = parse_args(["--stage", "staging", "list"])
    assert args.apply is False
    args = parse_args(["--stage", "staging", "--apply", "list"])
    assert args.apply is True


# ── set-donation: date sent and receipt status (pledge-1.1) ────────────────


def _published_cycle(**overrides: Any) -> PledgeCycle:
    fields: Dict[str, Any] = dict(
        cycle_id="2027-Q1",
        label="Q1 2027",
        vote_opens_at="2027-01-01T05:00:00Z",
        vote_closes_at=CLOSES,
        candidates=tuple(
            PledgeCandidate(c, f"Partner {c}", f"agr-{c}") for c in CANDIDATES
        ),
        results_published_at="2027-01-22T07:00:00Z",
        winner_cause_id="animal-welfare",
        tallies={"animal-welfare": 2},
    )
    fields.update(overrides)
    return PledgeCycle(**fields)


def test_set_donation_args():
    args = parse_args(
        [
            "--stage",
            "staging",
            "set-donation",
            "2027-Q1",
            "--amount-cents",
            "88200",
            "--status",
            "completed",
            "--sent-at",
            "2027-02-10 12:00",
            "--receipt-status",
            "received",
        ]
    )
    assert args.apply is False  # still a dry run by default
    assert args.sent_at == "2027-02-10 12:00"
    assert args.receipt_status == "received"


def test_set_donation_args_are_optional():
    args = parse_args(
        [
            "--stage",
            "staging",
            "set-donation",
            "2027-Q1",
            "--amount-cents",
            "1",
            "--status",
            "pending",
        ]
    )
    assert args.sent_at is None
    assert args.receipt_status is None


def test_set_donation_rejects_an_unknown_receipt_status():
    with pytest.raises(SystemExit):
        parse_args(
            [
                "--stage",
                "staging",
                "set-donation",
                "2027-Q1",
                "--amount-cents",
                "1",
                "--status",
                "completed",
                "--receipt-status",
                "lost",
            ]
        )


def test_set_donation_help_names_net_subscription_revenue(capsys):
    with pytest.raises(SystemExit):
        parse_args(["--stage", "staging", "set-donation", "--help"])
    text = " ".join(capsys.readouterr().out.split())
    assert "2% of net subscription revenue attributable to the quarter" in text


def test_plan_donation_converts_sent_at_from_new_york_to_utc():
    plan = plan_donation(
        _published_cycle(), 88200, "completed", "2027-02-10 12:00", "received"
    )
    assert plan == {
        "donation_amount_cents": 88200,
        "donation_status": "completed",
        "donation_sent_at": "2027-02-10T17:00:00Z",
        "donation_receipt_status": "received",
    }


def test_plan_donation_keeps_recorded_sent_at_and_receipt_when_not_given():
    current = _published_cycle(
        donation_amount_cents=88200,
        donation_status="completed",
        donation_sent_at="2027-02-10T17:00:00Z",
        donation_receipt_status="pending",
    )
    plan = plan_donation(current, 88200, "completed", None, "received")
    assert plan["donation_sent_at"] == "2027-02-10T17:00:00Z"
    assert plan["donation_receipt_status"] == "received"
    plan = plan_donation(current, 88200, "completed", None, None)
    assert plan["donation_receipt_status"] == "pending"


def test_plan_donation_drops_sent_at_when_going_back_to_pending():
    current = _published_cycle(
        donation_amount_cents=88200,
        donation_status="completed",
        donation_sent_at="2027-02-10T17:00:00Z",
    )
    plan = plan_donation(current, 88200, "pending", None, None)
    assert plan["donation_sent_at"] is None


def test_plan_donation_refuses_sent_at_on_a_pending_donation():
    with pytest.raises(AdminError):
        plan_donation(_published_cycle(), 1, "pending", "2027-02-10 12:00", None)


def test_plan_donation_refuses_a_malformed_sent_at():
    with pytest.raises(AdminError):
        plan_donation(_published_cycle(), 1, "completed", "Feb 10", None)


def test_plan_donation_needs_published_results():
    with pytest.raises(AdminError):
        plan_donation(
            _published_cycle(
                results_published_at=None, winner_cause_id=None, tallies=None
            ),
            1,
            "pending",
            None,
            None,
        )
