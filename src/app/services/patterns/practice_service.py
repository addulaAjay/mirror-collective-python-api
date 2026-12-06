"""rr-1.1 practice recommend / complete / feedback (handoff §11–§14).

* recommend: resolve the user's current snapshot; the request's
  ``snapshot_id`` must be it (else ``stale_snapshot``). Family and trend come
  from that server snapshot, never from the client or the global top loop.
* complete: recorded once per ``completion_event_id``; a duplicate returns the
  original outcome. The recommendation must be the caller's own.
* feedback: replaces the vote on an owned completion; it neither creates a
  completion nor extends the cooldown (completed_at is unchanged).

Completions and votes never change loop scores (§5): this module never writes
observations or snapshots.

Logs carry ids, versions and outcomes only — never the loop family, pool or
trend (§14: no private content in operational logs; the family is a user's
emotional pattern and every log line is bound to user_id).

Known gap (tracked with the observation-deletion work): nothing yet links a
recommendation to whether its snapshot's evidence still exists, so a live
recommendation stays completable (and a recommend replay returns it) after
the evidence behind it is deleted, until its short TTL expires (§13, §14). Snapshot reads may publish a new version when the
evidence changed, exactly as GET /echo/snapshot does.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import List, Optional

from ...models.practice_record import (
    Completion,
    PracticePayload,
    Recommendation,
    completion_id_for,
    recommendation_id_for,
)
from ...models.user_personalization import UserPersonalization
from ...repositories.practice_record_repo import PracticeRecordRepo
from ...repositories.user_personalization_repo import UserPersonalizationRepo
from .config import ScoringConfig, load_scoring_config
from .contract import LoopV11
from .practice_config import PracticeConfig, load_practice_config
from .practice_selector import CompletionView, SafetyPrefs, Selected, select_practice
from .snapshot_service import PatternSnapshotService

logger = logging.getLogger(__name__)


# A conditional put lost to a concurrent write, but a strongly consistent
# re-read still finds no row (e.g. the row expired/was deleted in between).
# Retryable: the same idempotency key resolves on the next attempt.
WRITE_IN_PROGRESS = "write_in_progress"
_RETRY_AFTER = timedelta(seconds=1)


class PracticeError(Exception):
    """A typed failure rendered as ``{error, message, next_eligible_at}``."""

    def __init__(
        self,
        code: str,
        status_code: int,
        message: str,
        next_eligible_at: Optional[datetime] = None,
    ):
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.message = message
        self.next_eligible_at = next_eligible_at


@dataclass(frozen=True)
class RecommendInput:
    snapshot_id: str
    loop_family: str
    trend_state: Optional[str]
    source_screen: str


@dataclass(frozen=True)
class CompleteInput:
    completion_event_id: str
    recommendation_id: str
    snapshot_id: str
    practice_id: str
    source_screen: str
    helpful: Optional[bool]


@dataclass(frozen=True)
class CompleteResult:
    completion: Completion
    created: bool  # False when a duplicate replayed the original outcome


def _in_progress(message: str, now: datetime) -> PracticeError:
    """409 the client may retry with the same key (Retry-After: 1)."""
    return PracticeError(WRITE_IN_PROGRESS, 409, message, now + _RETRY_AFTER)


def _safety(prefs: UserPersonalization) -> SafetyPrefs:
    return SafetyPrefs(
        no_breathwork=bool(prefs.flags.no_breathwork),
        disallow_types=frozenset(prefs.disallow_types or ()),
    )


def _views(completions: List[Completion]) -> List[CompletionView]:
    return [
        CompletionView(c.practice_id, c.loop_family, c.completed_at, c.helpful)
        for c in completions
    ]


class PracticeService:
    def __init__(
        self,
        records: PracticeRecordRepo,
        snapshots: PatternSnapshotService,
        prefs: UserPersonalizationRepo,
        cfg: Optional[PracticeConfig] = None,
        scoring: Optional[ScoringConfig] = None,
    ):
        self.records = records
        self.snapshots = snapshots
        self.prefs = prefs
        self.cfg = cfg or load_practice_config()
        self.scoring = scoring or load_scoring_config()

    # ── recommend ─────────────────────────────────────────────────────────

    async def recommend(
        self, user_id: str, req: RecommendInput, idempotency_key: str, now: datetime
    ) -> Recommendation:
        rec_id = recommendation_id_for(user_id, idempotency_key)
        replay = await self._replay_recommendation(user_id, rec_id, req, now)
        if replay is not None:
            return replay

        loop = await self._selected_loop(user_id, req, now)
        agency_low = (
            loop.loop_family == "agency"
            and self.scoring.agency_low_tag in loop.pattern_tags
        )
        prefs = await self.prefs.get_or_default(user_id)
        completions = await self.records.list_completions(
            user_id, since=now - timedelta(days=self.cfg.history_days), until=now
        )
        selection = select_practice(
            self.cfg,
            family=loop.loop_family,
            trend_state=loop.trend_state,
            agency_low=agency_low,
            prefs=_safety(prefs),
            completions=_views(completions),
            now=now,
        )
        if not isinstance(selection, Selected):
            if selection.reason == "cooldown_active":
                raise PracticeError(
                    "cooldown_active",
                    409,
                    "This pattern's practice is resting. Come back later.",
                    selection.next_eligible_at,
                )
            raise PracticeError(
                "no_eligible_practice",
                409,
                "No practice fits your settings for this pattern right now.",
            )

        p = selection.practice
        rec = Recommendation(
            user_id=user_id,
            recommendation_id=rec_id,
            snapshot_id=req.snapshot_id,
            loop_family=loop.loop_family,
            trend_state=loop.trend_state,
            source_screen=req.source_screen,
            pool=selection.pool,
            config_version=self.cfg.version,
            practice=PracticePayload(p.id, p.title, p.type, p.duration_sec, p.steps),
            created_at=now,
        )
        ttl = int((now + timedelta(days=self.cfg.recommendation_ttl_days)).timestamp())
        if not await self.records.create_recommendation(rec, ttl):
            # A concurrent request with the same key won the write.
            winner = await self._replay_recommendation(user_id, rec_id, req, now)
            if winner is None:
                raise _in_progress("Recommendation is being created", now)
            return winner
        logger.info(
            "rr-1.1 practice recommended rec=%s snapshot=%s practice=%s config=%s",
            rec_id,
            req.snapshot_id,
            p.id,
            self.cfg.version,
        )
        return rec

    async def _replay_recommendation(
        self, user_id: str, rec_id: str, req: RecommendInput, now: datetime
    ) -> Optional[Recommendation]:
        existing = await self.records.get_recommendation(user_id, rec_id, now)
        if existing is None:
            return None
        if not existing.request_matches(
            req.snapshot_id, req.loop_family, req.trend_state, req.source_screen
        ):
            raise PracticeError(
                "idempotency_conflict",
                409,
                "Idempotency-Key was already used for a different request",
            )
        return existing

    async def _selected_loop(
        self, user_id: str, req: RecommendInput, now: datetime
    ) -> LoopV11:
        snapshot = await self.snapshots.current(user_id, now=now)
        if snapshot.snapshot_id != req.snapshot_id:
            raise PracticeError(
                "stale_snapshot", 409, "Your patterns were updated. Reload them."
            )
        loop = next(
            (lp for lp in snapshot.loops if lp.loop_family == req.loop_family), None
        )
        if loop is None:
            raise PracticeError(
                "family_not_in_snapshot",
                422,
                "That pattern is not part of the current snapshot",
            )
        if loop.trend_state != req.trend_state:
            raise PracticeError(
                "trend_mismatch",
                422,
                "trend_state does not match the snapshot for this pattern",
            )
        return loop

    # ── complete ──────────────────────────────────────────────────────────

    async def complete(
        self, user_id: str, req: CompleteInput, now: datetime
    ) -> CompleteResult:
        cmp_id = completion_id_for(user_id, req.completion_event_id)
        replay = await self._replay_completion(user_id, cmp_id, req)
        if replay is not None:
            # Re-write the time-ordered copy: heals a crash between the two
            # writes of the original request.
            await self.records.put_completion_index(replay)
            return CompleteResult(replay, created=False)

        rec = await self.records.get_recommendation(user_id, req.recommendation_id, now)
        if rec is None:
            raise PracticeError(
                "recommendation_not_found", 404, "Recommendation not found"
            )
        if rec.snapshot_id != req.snapshot_id or rec.practice.id != req.practice_id:
            raise PracticeError(
                "recommendation_mismatch",
                422,
                "snapshot_id or practice_id does not match the recommendation",
            )

        completion = Completion(
            user_id=user_id,
            completion_id=cmp_id,
            completion_event_id=req.completion_event_id,
            recommendation_id=rec.recommendation_id,
            snapshot_id=rec.snapshot_id,
            practice_id=rec.practice.id,
            loop_family=rec.loop_family,
            trend_state=rec.trend_state,
            source_screen=req.source_screen,
            config_version=rec.config_version,
            helpful=req.helpful,
            completed_at=now,
        )
        if not await self.records.create_completion(completion):
            winner = await self._replay_completion(user_id, cmp_id, req)
            if winner is None:
                raise _in_progress("Completion is being recorded", now)
            await self.records.put_completion_index(winner)
            return CompleteResult(winner, created=False)
        await self.records.put_completion_index(completion)
        logger.info(
            "rr-1.1 practice completed cmp=%s rec=%s snapshot=%s practice=%s "
            "config=%s",
            cmp_id,
            rec.recommendation_id,
            rec.snapshot_id,
            rec.practice.id,
            rec.config_version,
        )
        return CompleteResult(completion, created=True)

    async def _replay_completion(
        self, user_id: str, cmp_id: str, req: CompleteInput
    ) -> Optional[Completion]:
        existing = await self.records.get_completion(user_id, cmp_id)
        if existing is None:
            return None
        if not existing.request_matches(
            req.recommendation_id, req.snapshot_id, req.practice_id, req.source_screen
        ):
            raise PracticeError(
                "idempotency_conflict",
                409,
                "completion_event_id was already used for a different completion",
            )
        return existing

    # ── feedback ──────────────────────────────────────────────────────────

    async def set_feedback(
        self,
        user_id: str,
        completion_id: str,
        helpful: Optional[bool],
        now: datetime,
    ) -> Optional[Completion]:
        """Replace the vote. None when the user owns no such completion."""
        existing = await self.records.get_completion(user_id, completion_id)
        if existing is None:
            return None
        updated = replace(existing, helpful=helpful, feedback_at=now)
        if not await self.records.replace_completion(updated):
            return None
        await self.records.put_completion_index(updated)
        return updated
