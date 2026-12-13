"""Account deletion removes every Reflection Room record (handoff §14).

Two halves, because a heavy account's bulk delete can outlast API Gateway's
29 s limit on DELETE /api/auth/account:

* On the request path (``AccountErasureRequester.request``), which is fast:
  1. write the account's ``~erased`` marker in the observations table. From
     then on the Reflection Room routes refuse the account
     (api/erasure_gate.py) and no queued capture result can write, so the
     data is unreadable at once even though rows still exist;
  2. send an erasure job to the account-erasure queue. If the send fails,
     run the cascade inline within a time budget instead.
* Off the request path (jobs/account_erasure_job.py), ``erase_reflection_room``
  deletes the rows from every table. Each step is idempotent, so SQS retries
  a partial failure; after the queue's maxReceiveCount the job parks in the
  DLQ, which is alarmed.

Every failure is logged at ERROR with ``ERASURE_FAILED_LOG`` and the user id
only; a CloudWatch metric filter alarms on that text (serverless.yml
AccountErasureFailureMetricFilter). Runbook:
docs/reflection-room-v1_1/ACCOUNT_ERASURE.md.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any, Awaitable, Callable, Dict, Optional, Protocol, Sequence

from ..repositories.echo_loop_state_repo import EchoLoopStateRepo
from ..repositories.pattern_observation_repo import PatternObservationRepo
from ..repositories.pattern_snapshot_repo import PatternSnapshotRepo
from ..repositories.pledge_cycle_repo import PledgeCycleRepo
from ..repositories.pledge_vote_repo import PledgeVoteRepo
from ..repositories.practice_completion_repo import PracticeCompletionRepo
from ..repositories.practice_record_repo import PracticeRecordRepo
from ..repositories.reflection_session_repo import ReflectionSessionRepo
from ..repositories.user_personalization_repo import UserPersonalizationRepo
from .patterns.capture.enqueue import SqsSender

logger = logging.getLogger(__name__)

# The metric filter matches this text; change both together.
ERASURE_FAILED_LOG = "reflection room erasure failed"

QUEUE_KEY = "SQS_ACCOUNT_ERASURE_QUEUE"
QUEUE_LOCAL_DEFAULT = "mc-account-erasure-development"
MESSAGE_TYPE = "account_erasure"
MAX_USER_ID_LENGTH = 128

MARK_TIMEOUT_SECONDS = 3.0
SEND_TIMEOUT_SECONDS = 3.0
# Inline fallback when the queue is unreachable. DELETE /api/auth/account
# still has Cognito and the profile to delete after this; API Gateway cuts at
# 29 s.
INLINE_TIMEOUT_SECONDS = 12.0

Step = Callable[[str], Awaitable[int]]
Send = Callable[[str], Awaitable[None]]


class InvalidErasureMessage(ValueError):
    pass


class ErasureIncomplete(Exception):
    """One or more tables still hold the user's rows; safe to retry."""

    def __init__(self, failed: Sequence[str]):
        super().__init__(f"erasure steps failed: {', '.join(failed)}")
        self.failed = tuple(failed)


@dataclass(frozen=True)
class ErasureStep:
    name: str
    run: Step


def pledge_votes_step(
    cycles: Optional[PledgeCycleRepo] = None, votes: Optional[PledgeVoteRepo] = None
) -> Step:
    """Delete the user's Mirror Pledge votes in every cycle.

    Votes are keyed by cycle (PK ``cycle_id``, SK ``user_id``), so the step
    walks every cycle id — test cycles included — and deletes the user's row
    in each. Published tallies are anonymous aggregates on the cycle row and
    stay as they are.
    """
    cycle_repo = cycles or PledgeCycleRepo()
    vote_repo = votes or PledgeVoteRepo()

    async def run(user_id: str) -> int:
        cycle_ids = await cycle_repo.list_cycle_ids()
        return await vote_repo.delete_for_user(user_id, cycle_ids)

    return run


def default_steps() -> Sequence[ErasureStep]:
    """Every Reflection Room table keyed by the user, plus Mirror Pledge votes.

    Observations go first: ``erase_user`` (re)writes the ``~erased`` marker
    before deleting, so even a job whose request-path marker write failed
    blocks reads and capture before anything else happens.
    """
    return (
        ErasureStep("pattern_observations", PatternObservationRepo().erase_user),
        ErasureStep("pattern_snapshots", PatternSnapshotRepo().delete_for_user),
        ErasureStep("practice_records", PracticeRecordRepo().delete_for_user),
        ErasureStep("practice_completions", PracticeCompletionRepo().delete_for_user),
        ErasureStep("user_personalization", UserPersonalizationRepo().delete_for_user),
        ErasureStep("echo_loop_state", EchoLoopStateRepo().delete_for_user),
        ErasureStep("reflection_sessions", ReflectionSessionRepo().delete_for_user),
        ErasureStep("pledge_votes", pledge_votes_step()),
    )


async def erase_reflection_room(
    user_id: str, steps: Optional[Sequence[ErasureStep]] = None
) -> Dict[str, int]:
    """Delete the user's rows from every table; returns rows removed per table.

    Runs every step even when an earlier one fails, then raises
    ``ErasureIncomplete`` naming the failed ones so the caller retries.
    """
    removed: Dict[str, int] = {}
    failed = []
    for step in steps if steps is not None else default_steps():
        try:
            removed[step.name] = await step.run(user_id)
        except Exception as exc:  # noqa: BLE001 — finish the others, then retry
            failed.append(step.name)
            logger.error(
                "%s: user_id=%s step=%s error_type=%s",
                ERASURE_FAILED_LOG,
                user_id,
                step.name,
                type(exc).__name__,
            )
    if failed:
        raise ErasureIncomplete(failed)
    logger.info("reflection room erased: user_id=%s rows=%s", user_id, removed)
    return removed


@dataclass(frozen=True)
class ErasureMessage:
    """Queue body. Ids only."""

    user_id: str
    requested_at: str

    @classmethod
    def for_user(cls, user_id: str, now: datetime) -> "ErasureMessage":
        msg = cls(user_id=user_id, requested_at=now.isoformat())
        msg.validate()
        return msg

    def validate(self) -> None:
        uid = self.user_id
        if not isinstance(uid, str) or not uid.strip():
            raise InvalidErasureMessage("user_id missing")
        if len(uid) > MAX_USER_ID_LENGTH or uid != uid.strip():
            raise InvalidErasureMessage("user_id malformed")

    def to_body(self) -> str:
        return json.dumps(
            {
                "type": MESSAGE_TYPE,
                "user_id": self.user_id,
                "requested_at": self.requested_at,
            }
        )

    @classmethod
    def from_body(cls, body: str) -> "ErasureMessage":
        try:
            data = json.loads(body)
        except (TypeError, ValueError) as exc:
            raise InvalidErasureMessage("body is not JSON") from exc
        if not isinstance(data, dict) or data.get("type") != MESSAGE_TYPE:
            raise InvalidErasureMessage("not an account erasure message")
        msg = cls(
            user_id=data.get("user_id"),  # type: ignore[arg-type]
            requested_at=str(data.get("requested_at") or ""),
        )
        msg.validate()
        return msg


class ErasureMarker(Protocol):
    async def mark_erased(self, user_id: str) -> None: ...


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class AccountErasureRequester:
    """The request-path half. ``request`` never raises."""

    def __init__(
        self,
        *,
        marker: ErasureMarker,
        send: Send,
        run_inline: Callable[[str], Awaitable[Any]] = erase_reflection_room,
        now: Callable[[], datetime] = _utc_now,
        mark_timeout: float = MARK_TIMEOUT_SECONDS,
        send_timeout: float = SEND_TIMEOUT_SECONDS,
        inline_timeout: float = INLINE_TIMEOUT_SECONDS,
    ):
        self._marker = marker
        self._send = send
        self._run_inline = run_inline
        self._now = now
        self._mark_timeout = mark_timeout
        self._send_timeout = send_timeout
        self._inline_timeout = inline_timeout

    async def request(self, user_id: str) -> bool:
        """True when the erasure is queued or already done."""
        try:
            msg = ErasureMessage.for_user(user_id, self._now())
        except InvalidErasureMessage as exc:
            logger.error("%s: stage=request reason=%s", ERASURE_FAILED_LOG, exc)
            return False
        await self._mark(user_id)
        try:
            await asyncio.wait_for(self._send(msg.to_body()), self._send_timeout)
            logger.info("reflection room erasure queued: user_id=%s", user_id)
            return True
        except Exception as exc:  # noqa: BLE001 — fall back to inline
            logger.warning(
                "reflection room erasure enqueue failed, erasing inline: "
                "user_id=%s error_type=%s",
                user_id,
                type(exc).__name__,
            )
        try:
            await asyncio.wait_for(self._run_inline(user_id), self._inline_timeout)
            return True
        except Exception as exc:  # noqa: BLE001 — account deletion must succeed
            logger.error(
                "%s: user_id=%s stage=inline error_type=%s. Re-send the "
                "erasure job for this user (ACCOUNT_ERASURE.md).",
                ERASURE_FAILED_LOG,
                user_id,
                type(exc).__name__,
            )
            return False

    async def _mark(self, user_id: str) -> None:
        try:
            await asyncio.wait_for(
                self._marker.mark_erased(user_id), self._mark_timeout
            )
        except Exception as exc:  # noqa: BLE001 — the job writes it again
            logger.error(
                "%s: user_id=%s stage=mark error_type=%s. Reads stay open "
                "until the erasure job runs.",
                ERASURE_FAILED_LOG,
                user_id,
                type(exc).__name__,
            )


@lru_cache(maxsize=1)
def get_account_erasure_requester() -> AccountErasureRequester:
    """Process-wide, so the queue URL is resolved once."""
    from ..core.resource_names import resource_name

    return AccountErasureRequester(
        marker=PatternObservationRepo(),
        send=SqsSender(resource_name(QUEUE_KEY, QUEUE_LOCAL_DEFAULT)),
    )
