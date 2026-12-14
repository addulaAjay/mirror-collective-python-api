"""Mirror Pledge read model and vote (contract pledge-1.1).

``state`` builds the body of GET /api/pledge/state; ``vote`` casts one vote.
Both take the server clock from the caller. Wire bodies are plain dicts in
the contract's shape; tallies and partner agreement references never leave
this module.

Eligibility (``eligible_to_vote`` and ``not_eligible``) is an injected
predicate; the routes wire ``entitlements.is_paid_member`` — active paid
members only, no trials (pledge-1.1).

The ledger keeps one entry per published quarter (``ledger.history``, newest
first; ``latest`` is its head) with the donation status, amount and date sent
once completed, and the receipt status.

One vote per user per cycle is the ``pledge-votes`` key: a single conditional
put (``PledgeVoteRepo.put_if_absent``). A retry with the same cause gets the
stored vote back (created=False); a different cause is ``already_voted``.
Concurrent submits are settled by the same condition: one row wins.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence

from ...models.pledge import PledgeCycle, PledgeVote
from ...repositories.pledge_cycle_repo import PledgeCycleRepo
from ...repositories.pledge_vote_repo import PledgeVoteRepo
from .cause_catalog import Cause, CauseCatalog
from .phase import (
    derive_phase,
    latest_cycle,
    published_newest_first,
    visible_cycles,
    vote_window_error,
)

logger = logging.getLogger(__name__)

CONTRACT_VERSION = "pledge-1.1"
CONTRIBUTION_PERCENT = 2
# DynamoDB keys are limited to 1 KB; a longer path id cannot name a cycle.
MAX_CYCLE_ID_LEN = 128

Eligibility = Callable[[str], Awaitable[bool]]
TesterCheck = Callable[[Optional[str]], bool]


class PledgeError(Exception):
    """A typed refusal: ``{"error": code, "message": message, **extra}``."""

    def __init__(
        self,
        code: str,
        status_code: int,
        message: str,
        extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.message = message
        self.extra: Dict[str, Any] = dict(extra or {})


@dataclass(frozen=True)
class VoteResult:
    vote: PledgeVote
    created: bool


def iso_utc(now: datetime) -> str:
    return now.isoformat().replace("+00:00", "Z")


def vote_body(vote: PledgeVote) -> Dict[str, str]:
    return {"cause_id": vote.cause_id, "created_at": vote.created_at}


class PledgeService:
    def __init__(
        self,
        cycles: PledgeCycleRepo,
        votes: PledgeVoteRepo,
        catalog: CauseCatalog,
        is_eligible: Eligibility,
        is_tester: TesterCheck,
    ) -> None:
        self._cycles = cycles
        self._votes = votes
        self._causes = catalog.by_id()
        self._is_eligible = is_eligible
        self._is_tester = is_tester

    # ── GET /state ──────────────────────────────────────────────────────────

    async def state(self, user_id: str, now: datetime) -> Dict[str, Any]:
        pool = visible_cycles(
            await self._cycles.list_cycles(include_test=True),
            self._is_tester(user_id),
        )
        cycle = latest_cycle(pool)
        phase = derive_phase(cycle, now)
        my_vote = None
        if cycle is not None:
            stored = await self._votes.get(cycle.cycle_id, user_id)
            my_vote = vote_body(stored) if stored else None
        return {
            "contract_version": CONTRACT_VERSION,
            "phase": phase,
            "contribution_percent": CONTRIBUTION_PERCENT,
            "cycle": self._cycle_body(cycle, phase) if cycle else None,
            "my_vote": my_vote,
            "eligible_to_vote": await self._is_eligible(user_id),
            "ledger": self._ledger(pool),
        }

    def _cause(self, cause_id: str) -> Cause:
        cause = self._causes.get(cause_id)
        if cause is None:
            # pledge_admin.py only accepts catalog causes; a row that names
            # another one was written by hand and must be fixed, not guessed.
            logger.error("pledge cycle names a cause outside the catalog: %s", cause_id)
            raise KeyError(cause_id)
        return cause

    def _cycle_body(self, cycle: PledgeCycle, phase: str) -> Dict[str, Any]:
        candidates: List[Dict[str, Any]] = []
        for c in cycle.candidates:
            cause = self._cause(c.cause_id)
            candidates.append(
                {
                    "cause_id": c.cause_id,
                    "name": cause.name,
                    "description": cause.description,
                    "icon": cause.icon,
                    "partner_name": c.partner_name,
                }
            )
        return {
            "cycle_id": cycle.cycle_id,
            "label": cycle.label,
            "vote_opens_at": cycle.vote_opens_at,
            "vote_closes_at": cycle.vote_closes_at,
            "results_published_at": cycle.results_published_at,
            "candidates": candidates,
            "winner_cause_id": cycle.winner_cause_id if phase == "results" else None,
        }

    def _ledger(self, pool: Sequence[PledgeCycle]) -> Dict[str, Any]:
        total = sum(
            c.donation_amount_cents or 0
            for c in pool
            if c.donation_status == "completed"
        )
        history = [
            self._entry(c)
            for c in published_newest_first(pool)
            if c.winner_cause_id is not None
        ]
        return {
            "total_donated_cents": total,
            "latest": history[0] if history else None,
            "history": history,
        }

    def _entry(self, cycle: PledgeCycle) -> Dict[str, Any]:
        winner = next(
            c for c in cycle.candidates if c.cause_id == cycle.winner_cause_id
        )
        completed = cycle.donation_status == "completed"
        return {
            "cycle_id": cycle.cycle_id,
            "label": cycle.label,
            "cause_id": winner.cause_id,
            "cause_name": self._cause(winner.cause_id).name,
            "partner_name": winner.partner_name,
            # Only a finance-confirmed (completed) amount or date is shown.
            "amount_cents": cycle.donation_amount_cents if completed else None,
            "status": "completed" if completed else "pending",
            "sent_at": cycle.donation_sent_at if completed else None,
            "receipt_status": cycle.donation_receipt_status,
        }

    # ── POST votes ──────────────────────────────────────────────────────────

    async def vote(
        self, user_id: str, cycle_id: str, cause_id: Any, now: datetime
    ) -> VoteResult:
        if not isinstance(cause_id, str) or not cause_id:
            raise PledgeError("invalid_cause", 422, "cause_id is required")
        cycle = await self._find_cycle(user_id, cycle_id)

        window = vote_window_error(cycle, now)
        if window == "voting_not_open":
            raise PledgeError(window, 409, "Voting has not opened for this cycle")
        if window == "voting_closed":
            raise PledgeError(window, 409, "Voting has closed for this cycle")

        if cause_id not in cycle.candidate_ids:
            raise PledgeError("invalid_cause", 422, "Not a cause in this cycle")
        if not await self._is_eligible(user_id):
            raise PledgeError(
                "not_eligible", 403, "Voting is open to active paid members"
            )

        candidate = PledgeVote(cycle.cycle_id, user_id, cause_id, iso_utc(now))
        stored, created = await self._votes.put_if_absent(candidate)
        if not created and stored.cause_id != cause_id:
            raise PledgeError(
                "already_voted",
                409,
                "You have already voted in this cycle",
                {"my_vote": vote_body(stored)},
            )
        return VoteResult(vote=stored, created=created)

    async def _find_cycle(self, user_id: str, cycle_id: str) -> PledgeCycle:
        not_found = PledgeError("cycle_not_found", 404, "Cycle not found")
        if not cycle_id or len(cycle_id) > MAX_CYCLE_ID_LEN:
            raise not_found
        cycle = await self._cycles.get(cycle_id)
        if cycle is None:
            raise not_found
        if cycle.is_test and not self._is_tester(user_id):
            raise not_found  # a smoke-test cycle does not exist for real users
        return cycle
