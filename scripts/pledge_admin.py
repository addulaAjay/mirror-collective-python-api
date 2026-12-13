"""Mirror Pledge operator CLI. Dry run by default; ``--apply`` writes.

Not deployed (serverless packages src/ only). Table names come from the stage
via resource_names, like the other operator scripts. Times are entered in
America/New_York and stored in UTC.

    # list / show (read-only)
    python -m scripts.pledge_admin --stage staging list [--include-test]
    python -m scripts.pledge_admin --stage staging show 2027-Q1

    # create a cycle: exactly 3 candidates, each cause_id|partner|agreement_ref
    python -m scripts.pledge_admin --stage staging create-cycle \\
        --cycle-id 2027-Q1 --label "Q1 2027" \\
        --opens "2027-01-01 00:00" --closes "2027-01-22 00:00" \\
        --candidate "mental-health|Partner A|AGR-2027-001" \\
        --candidate "animal-welfare|Best Friends Animal Society|AGR-2027-002" \\
        --candidate "women-cancer|SHARE Cancer Support|AGR-2027-003" \\
        [--test]   # cycle id must then start with "test-"
        [--apply]

    # after close: count (strongly consistent), pick the winner, publish once
    python -m scripts.pledge_admin --stage staging close-and-publish 2027-Q1 \\
        [--winner mental-health]   # required only to break a tie
        [--apply]

    # donation pool: 2% of net subscription revenue attributable to the
    # quarter (admin-entered), or an explicit amount
    python -m scripts.pledge_admin --stage staging set-donation 2027-Q1 \\
        --revenue-cents 4410000 --status pending [--apply]
    # once sent: the date it went out (America/New_York) and the receipt
    python -m scripts.pledge_admin --stage staging set-donation 2027-Q1 \\
        --amount-cents 88200 --status completed \\
        --sent-at "2027-02-10 12:00" --receipt-status pending [--apply]
    # later, when the partner's receipt arrives (date sent is kept)
    python -m scripts.pledge_admin --stage staging set-donation 2027-Q1 \\
        --amount-cents 88200 --status completed --receipt-status received [--apply]

    # recount at any time (read-only; compares with the published tallies)
    python -m scripts.pledge_admin --stage staging recount 2027-Q1

Production writes additionally need ``--confirm <stage>``.

Rules enforced here (the repo enforces the rest):
  * only catalog causes; every candidate needs a partner agreement reference;
  * a tie at the top is refused unless ``--winner`` names a tied leader; a
    clear winner cannot be overridden; zero votes is refused outright;
  * only votes with created_at < vote_closes_at count;
  * results publish once, and only after the vote window has closed;
  * a date sent only on a completed donation; going back to pending drops
    it. A date sent or receipt status not given is kept from the row.

Exit codes: 0 ok, 1 refused or failed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from scripts.tester_migration.spec import stage_name
from src.app.models.pledge import (
    DONATION_STATUSES,
    RECEIPT_STATUSES,
    TEST_CYCLE_PREFIX,
    PledgeCandidate,
    PledgeCycle,
    PledgeVote,
)
from src.app.services.pledge.cause_catalog import load_cause_catalog
from src.app.services.pledge.phase import parse_utc

LOCAL_TZ = ZoneInfo("America/New_York")
CONTRIBUTION_PERCENT = 2
CANDIDATES_PER_CYCLE = 3
CYCLES_KEY = "DYNAMODB_PLEDGE_CYCLES_TABLE"
VOTES_KEY = "DYNAMODB_PLEDGE_VOTES_TABLE"


class AdminError(Exception):
    """An operator input or state the CLI refuses."""


# ── pure logic (unit-tested without AWS) ─────────────────────────────────────


def utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def local_to_utc_iso(value: str) -> str:
    """``"2027-01-01 00:00"`` in America/New_York -> ``"2027-01-01T05:00:00Z"``."""
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError as exc:
        raise AdminError(f"not a date/time: {value!r}") from exc
    if parsed.tzinfo is not None:
        raise AdminError(f"give New York local time without an offset: {value!r}")
    return utc_iso(parsed.replace(tzinfo=LOCAL_TZ))


def parse_candidate(spec: str) -> PledgeCandidate:
    parts = [p.strip() for p in spec.split("|")]
    if len(parts) != 3 or not all(parts):
        raise AdminError(
            f"candidate must be 'cause_id|partner_name|partner_agreement_ref': {spec!r}"
        )
    cause_id, partner, agreement = parts
    known = load_cause_catalog().by_id()
    if cause_id not in known:
        raise AdminError(f"{cause_id!r} is not in the catalog: {sorted(known)}")
    return PledgeCandidate(cause_id, partner, agreement)


def build_cycle(
    cycle_id: str,
    label: str,
    opens_local: str,
    closes_local: str,
    candidate_specs: Sequence[str],
    test: bool,
) -> PledgeCycle:
    if test != cycle_id.startswith(TEST_CYCLE_PREFIX):
        raise AdminError(
            f"--test and a {TEST_CYCLE_PREFIX!r} cycle id go together: {cycle_id!r}"
        )
    if len(candidate_specs) != CANDIDATES_PER_CYCLE:
        raise AdminError(f"a cycle needs exactly {CANDIDATES_PER_CYCLE} candidates")
    candidates = tuple(parse_candidate(s) for s in candidate_specs)
    try:
        return PledgeCycle(
            cycle_id=cycle_id,
            label=label,
            vote_opens_at=local_to_utc_iso(opens_local),
            vote_closes_at=local_to_utc_iso(closes_local),
            candidates=candidates,
            is_test=test,
        )
    except ValueError as exc:
        raise AdminError(str(exc)) from exc


def tally_votes(
    votes: Iterable[PledgeVote], candidate_ids: Sequence[str], closes_at: str
) -> Dict[str, int]:
    """Votes per candidate, counting only created_at < closes_at (as times)."""
    close = parse_utc(closes_at)
    tallies = {cause_id: 0 for cause_id in candidate_ids}
    for vote in votes:
        if vote.cause_id in tallies and parse_utc(vote.created_at) < close:
            tallies[vote.cause_id] += 1
    return tallies


def choose_winner(tallies: Mapping[str, int], override: Optional[str]) -> str:
    """The cause with most votes. A tie needs ``override`` naming one of the
    tied leaders; a clear leader cannot be overridden; zero votes refuses."""
    if sum(tallies.values()) == 0:
        raise AdminError("no votes were cast; refusing to publish a winner")
    top = max(tallies.values())
    leaders = sorted(c for c, n in tallies.items() if n == top)
    if override is None:
        if len(leaders) > 1:
            raise AdminError(
                f"tie between {leaders} at {top} votes; pass --winner to break it"
            )
        return leaders[0]
    if override not in leaders:
        raise AdminError(f"{override!r} is not a tied leader {leaders}")
    return override


def donation_amount(
    revenue_cents: Optional[int], amount_cents: Optional[int]
) -> Tuple[int, str]:
    """(amount in cents, human explanation). Exactly one source is allowed:
    2% of net subscription revenue attributable to the quarter (rounded half
    up to the cent), or an explicit amount."""
    if (revenue_cents is None) == (amount_cents is None):
        raise AdminError("give exactly one of --revenue-cents or --amount-cents")
    if revenue_cents is not None:
        if revenue_cents < 0:
            raise AdminError("--revenue-cents must be >= 0")
        amount = (revenue_cents * CONTRIBUTION_PERCENT + 50) // 100
        return amount, (
            f"{CONTRIBUTION_PERCENT}% of net subscription revenue "
            f"{revenue_cents} cents "
            f"= {revenue_cents} * {CONTRIBUTION_PERCENT} / 100 "
            f"= {amount} cents (${amount / 100:,.2f})"
        )
    if amount_cents is None or amount_cents < 0:
        raise AdminError("--amount-cents must be >= 0")
    return amount_cents, (
        f"explicit amount {amount_cents} cents (${amount_cents / 100:,.2f}); "
        f"it should equal {CONTRIBUTION_PERCENT}% of net subscription revenue "
        "attributable to the quarter"
    )


def plan_donation(
    current: PledgeCycle,
    amount_cents: int,
    status: str,
    sent_at_local: Optional[str],
    receipt_status: Optional[str],
) -> Dict[str, Any]:
    """The donation record to write, validated against the cycle.

    ``sent_at_local`` is America/New_York and stored in UTC. A date sent or
    receipt status not given is carried over from the row, except that a
    date sent is dropped when the status is no longer completed.
    """
    if current.results_published_at is None:
        raise AdminError(f"{current.cycle_id} has no published results yet")
    if sent_at_local is not None:
        if status != "completed":
            raise AdminError("--sent-at needs --status completed")
        sent_at: Optional[str] = local_to_utc_iso(sent_at_local)
    else:
        sent_at = current.donation_sent_at if status == "completed" else None
    receipt = (
        receipt_status
        if receipt_status is not None
        else current.donation_receipt_status
    )
    record: Dict[str, Any] = {
        "donation_amount_cents": amount_cents,
        "donation_status": status,
        "donation_sent_at": sent_at,
        "donation_receipt_status": receipt,
    }
    try:
        current.with_changes(**record)
    except ValueError as exc:
        raise AdminError(str(exc)) from exc
    return record


# ── CLI ──────────────────────────────────────────────────────────────────────


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="pledge_admin", description=__doc__.split("\n")[0])
    p.add_argument("--stage", required=True, help="e.g. staging, production-v2")
    p.add_argument("--apply", action="store_true", help="write (default: dry run)")
    p.add_argument("--confirm", help="repeat the stage name to write to production")
    sub = p.add_subparsers(dest="command", required=True)

    ls = sub.add_parser("list", help="list cycles")
    ls.add_argument("--include-test", action="store_true")

    show = sub.add_parser("show", help="show one cycle")
    show.add_argument("cycle_id")

    create = sub.add_parser("create-cycle", help="create a cycle")
    create.add_argument("--cycle-id", required=True)
    create.add_argument("--label", required=True)
    create.add_argument("--opens", required=True, help="America/New_York local")
    create.add_argument("--closes", required=True, help="America/New_York local")
    create.add_argument("--candidate", action="append", default=[], required=True)
    create.add_argument("--test", action="store_true")

    close = sub.add_parser("close-and-publish", help="tally and publish results")
    close.add_argument("cycle_id")
    close.add_argument("--winner", help="break a tie between tied leaders")

    donation = sub.add_parser(
        "set-donation",
        help="record the donation",
        description=(
            "Record a quarter's donation. The pool is 2% of net subscription "
            "revenue attributable to the quarter, entered by an admin."
        ),
    )
    donation.add_argument("cycle_id")
    donation.add_argument(
        "--revenue-cents",
        type=int,
        help="net subscription revenue attributable to the quarter; 2%% is donated",
    )
    donation.add_argument("--amount-cents", type=int, help="explicit amount")
    donation.add_argument("--status", required=True, choices=DONATION_STATUSES)
    donation.add_argument(
        "--sent-at",
        help="date/time the donation was sent, America/New_York (completed only)",
    )
    donation.add_argument("--receipt-status", choices=RECEIPT_STATUSES)

    recount = sub.add_parser("recount", help="recount votes (read-only)")
    recount.add_argument("cycle_id")
    return p.parse_args(argv)


def _print(obj: object) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=False, default=str))


def _bind_stage(stage: str) -> Dict[str, str]:
    names = {key: stage_name(key, stage) for key in (CYCLES_KEY, VOTES_KEY)}
    os.environ.update(names)
    return names


def _check_write(args: argparse.Namespace) -> bool:
    """True when this run may write."""
    if not args.apply:
        print("DRY RUN: nothing written. Re-run with --apply to write.")
        return False
    if args.stage.startswith("prod") and args.confirm != args.stage:
        raise AdminError(f"writing to {args.stage} needs --confirm {args.stage}")
    return True


async def _require(cycles, cycle_id: str) -> PledgeCycle:
    cycle = await cycles.get(cycle_id)
    if cycle is None:
        raise AdminError(f"no cycle {cycle_id!r}")
    return cycle


async def _count(cycles, votes, cycle_id: str) -> Tuple[PledgeCycle, Dict[str, int]]:
    cycle = await _require(cycles, cycle_id)
    all_votes: List[PledgeVote] = await votes.list_for_cycle(cycle_id)
    tallies = tally_votes(all_votes, cycle.candidate_ids, cycle.vote_closes_at)
    late = len(all_votes) - sum(tallies.values())
    print(f"{cycle_id}: {len(all_votes)} vote rows, {late} not counted (late/other)")
    return cycle, tallies


async def run(args: argparse.Namespace) -> None:
    from src.app.repositories.pledge_cycle_repo import PledgeCycleRepo
    from src.app.repositories.pledge_vote_repo import PledgeVoteRepo

    print(f"stage {args.stage}: {_bind_stage(args.stage)}")
    cycles, votes = PledgeCycleRepo(), PledgeVoteRepo()

    if args.command == "list":
        for c in await cycles.list_cycles(include_test=args.include_test):
            published = c.results_published_at or "-"
            print(
                f"{c.cycle_id}\t{c.label}\t{c.vote_opens_at} -> {c.vote_closes_at}"
                f"\tpublished={published}\twinner={c.winner_cause_id or '-'}"
                f"\tdonation={c.donation_status or '-'}:{c.donation_amount_cents}"
                f"\tsent={c.donation_sent_at or '-'}"
                f"\treceipt={c.donation_receipt_status or '-'}"
            )
        return

    if args.command == "show":
        _print((await _require(cycles, args.cycle_id)).to_dynamodb_item())
        return

    if args.command == "create-cycle":
        cycle = build_cycle(
            args.cycle_id,
            args.label,
            args.opens,
            args.closes,
            args.candidate,
            args.test,
        )
        _print(cycle.to_dynamodb_item())
        if _check_write(args):
            await cycles.create(cycle)
            print(f"created {cycle.cycle_id}")
        return

    if args.command == "recount":
        cycle, tallies = await _count(cycles, votes, args.cycle_id)
        _print({"recount": tallies, "published": cycle.tallies})
        if cycle.tallies is not None and dict(cycle.tallies) != tallies:
            print("WARNING: recount differs from the published tallies")
        return

    if args.command == "close-and-publish":
        now = datetime.now(timezone.utc)
        cycle, tallies = await _count(cycles, votes, args.cycle_id)
        if cycle.results_published_at is not None:
            raise AdminError(f"{cycle.cycle_id} already published")
        if now < parse_utc(cycle.vote_closes_at):
            raise AdminError(f"voting is open until {cycle.vote_closes_at}")
        winner = choose_winner(tallies, args.winner)
        published_at = utc_iso(now)
        _print({"tallies": tallies, "winner": winner, "published_at": published_at})
        if _check_write(args):
            await cycles.publish_results(cycle.cycle_id, winner, tallies, published_at)
            print(f"published {cycle.cycle_id}: {winner}")
        return

    if args.command == "set-donation":
        amount, explanation = donation_amount(args.revenue_cents, args.amount_cents)
        print(explanation)
        cycle = await _require(cycles, args.cycle_id)
        record = plan_donation(
            cycle, amount, args.status, args.sent_at, args.receipt_status
        )
        _print(record)
        if _check_write(args):
            await cycles.update_donation(
                cycle.cycle_id,
                amount,
                args.status,
                sent_at=record["donation_sent_at"],
                receipt_status=record["donation_receipt_status"],
            )
            print(f"donation recorded for {cycle.cycle_id}")
        return

    raise AdminError(f"unknown command {args.command}")  # pragma: no cover


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    try:
        asyncio.run(run(args))
    except AdminError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
