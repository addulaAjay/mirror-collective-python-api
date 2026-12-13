"""Mirror Pledge phase, derived at read time (contract pledge-1.0, unchanged in 1.1).

There is no stored status and no cron: the phase of a cycle is a function of
its timestamps and the server clock (UTC).

  no cycle                          -> no_cycle
  now <  vote_opens_at              -> upcoming
  opens <= now < vote_closes_at     -> voting_open
  closes <= now, not published      -> voting_closed
  results_published_at is set       -> results

Timestamps are parsed and compared as datetimes, never as text: a fractional
"...05:00:00.5Z" sorts before "...05:00:00Z" as a string.

Test cycles (``test-`` prefix) exist for production smoke tests. Real users
never see them. An allowlisted tester sees test cycles only while no real
cycle exists, which is exactly the window of the production smoke test
(before the first real cycle is created). Votes are a different question:
testers may vote in any test cycle by id (see PledgeService.vote).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import List, Literal, Optional, Sequence

from ...models.pledge import PledgeCycle

Phase = Literal["no_cycle", "upcoming", "voting_open", "voting_closed", "results"]
WindowError = Literal["voting_not_open", "voting_closed"]


def parse_utc(value: str) -> datetime:
    """ISO-8601 with an offset or ``Z`` -> aware UTC datetime.

    A naive timestamp is refused (ValueError): its zone would be a guess.
    """
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError(f"timestamp has no UTC offset: {value!r}")
    return parsed.astimezone(timezone.utc)


def derive_phase(cycle: Optional[PledgeCycle], now: datetime) -> Phase:
    if cycle is None:
        return "no_cycle"
    if cycle.results_published_at is not None:
        return "results"
    if now < parse_utc(cycle.vote_opens_at):
        return "upcoming"
    if now < parse_utc(cycle.vote_closes_at):
        return "voting_open"
    return "voting_closed"


def vote_window_error(cycle: PledgeCycle, now: datetime) -> Optional[WindowError]:
    """Why a vote cannot be cast in ``cycle`` now, or None when it can."""
    phase = derive_phase(cycle, now)
    if phase == "upcoming":
        return "voting_not_open"
    if phase in ("voting_closed", "results"):
        return "voting_closed"
    return None


def _order_key(cycle: PledgeCycle) -> tuple:
    return (parse_utc(cycle.vote_opens_at), cycle.cycle_id)


def latest_cycle(cycles: Sequence[PledgeCycle]) -> Optional[PledgeCycle]:
    """The cycle that opens last (the current or the next one)."""
    return max(cycles, key=_order_key) if cycles else None


def published_newest_first(cycles: Sequence[PledgeCycle]) -> List[PledgeCycle]:
    """Every cycle whose results are published, latest first (the ledger)."""
    done = [c for c in cycles if c.results_published_at is not None]
    return sorted(done, key=_order_key, reverse=True)


def visible_cycles(cycles: Sequence[PledgeCycle], is_tester: bool) -> List[PledgeCycle]:
    """The cycles this caller's /state is computed from (phase and ledger)."""
    real = [c for c in cycles if not c.is_test]
    if real or not is_tester:
        return real
    return [c for c in cycles if c.is_test]
