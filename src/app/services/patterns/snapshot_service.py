"""Build and publish a user's rr-1.1 snapshot from stored observations
(handoff §5–§7, §13, §14).

``build`` is the read → score → assemble step. ``current`` is what
GET /echo/snapshot, the extraction pipeline and practice recommendation use:
it builds from the evidence as it is now and, if that differs from the
published snapshot, publishes a new immutable version (see
snapshot_identity.py for why ids are chained, and pattern_snapshot_repo.py for
the optimistic publish). Because every read recomputes from evidence, a
deletion, a new observation or a freshness expiry is reflected immediately and
the returned ``snapshot_id`` is always the current one. Readers that use the
stored pointer without rebuilding (chat preflight) rely on evidence deletion
invalidating it (``PatternSnapshotRepo.invalidate``, called from
capture/erasure.py); ``current`` republishes an invalidated pointer even when
the rebuilt content is unchanged.

Per-read overlays (not part of the snapshot's identity):
  * ``motif_session`` — the quiz motif; expiry changes the motif only (§16)
  * ``analysis_status`` — extraction pipeline state for the newest source:
    ``pending`` while it is queued (marker written at enqueue), ``error`` if
    extraction failed or it stayed pending past
    ``analysis_pending_timeout_minutes``, else ``complete``
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Sequence, Tuple

from ...core.exceptions import InternalServerError
from ...models.pattern_observation import ObservationRecord, SourceRecord
from ...repositories.pattern_observation_repo import PatternObservationRepo
from ...repositories.pattern_snapshot_repo import PatternSnapshotRepo, PublishedSnapshot
from .config import FAMILIES, ScoringConfig, load_scoring_config
from .content import PatternContent, load_content
from .contract import AnalysisStatus, LoopFamily, MotifSession, SnapshotV11
from .scorer import FamilyScore, Observation, score_family
from .snapshot_builder import build_snapshot
from .snapshot_identity import content_hash, snapshot_id

logger = logging.getLogger(__name__)

_EPS = 1e-9
_MAX_PUBLISH_ATTEMPTS = 3
_UNPUBLISHED_ID = "snap_unpublished"

Scores = List[Optional[FamilyScore]]


def _to_observation(rec: ObservationRecord) -> Observation:
    return Observation(
        family=rec.loop_family,
        observed_at=rec.observed_at,
        raw_level=rec.raw_level,
        pattern_tags=tuple(rec.pattern_tags),
    )


def evidence_lookback(cfg: ScoringConfig) -> timedelta:
    """Oldest evidence any active family can need: a family last seen
    ``freshness_days`` ago still scores its baseline back to t − 2W."""
    return timedelta(days=cfg.freshness_days + 2 * cfg.window_days)


def latest_source(
    sources: Sequence[SourceRecord], now: datetime
) -> Optional[SourceRecord]:
    """The user's newest source (by when it was said, then last status)."""
    seen = [s for s in sources if s.observed_at <= now]
    if not seen:
        return None
    return max(seen, key=lambda s: (s.observed_at, s.processed_at))


def effective_status(
    source: SourceRecord, now: datetime, pending_timeout: timedelta
) -> AnalysisStatus:
    """``pending`` past the timeout is ``error``: the extraction is lost or
    stuck, and the app should offer Retry instead of polling forever."""
    if source.status == "pending":
        return "error" if now - source.processed_at > pending_timeout else "pending"
    return source.status


def _analysis_status(
    sources: Sequence[SourceRecord], now: datetime, pending_timeout: timedelta
) -> AnalysisStatus:
    """Status of the newest source: queued -> pending, failed or timed out ->
    error. A newer success clears an older error or stuck pending."""
    latest = latest_source(sources, now)
    if latest is None:
        return "complete"
    return effective_status(latest, now, pending_timeout)


class PatternSnapshotService:
    def __init__(
        self,
        repo: PatternObservationRepo,
        cfg: Optional[ScoringConfig] = None,
        content: Optional[PatternContent] = None,
        snapshots: Optional[PatternSnapshotRepo] = None,
    ):
        self.repo = repo
        self.cfg = cfg or load_scoring_config()
        self.content = content or load_content()
        self.snapshots = snapshots

    @property
    def lookback(self) -> timedelta:
        return evidence_lookback(self.cfg)

    @property
    def pending_timeout(self) -> timedelta:
        return timedelta(minutes=self.cfg.analysis_pending_timeout_minutes)

    # ── evidence → scores ─────────────────────────────────────────────────

    async def _evaluate(
        self, user_id: str, now: datetime
    ) -> Tuple[Scores, AnalysisStatus]:
        since = now - self.lookback
        window = await self.repo.load_window(user_id, since)
        floor = self.cfg.min_confidence - _EPS

        by_family: Dict[LoopFamily, List[Observation]] = {f: [] for f in FAMILIES}
        for rec in window.observations:
            if rec.confidence >= floor and rec.observed_at <= now:
                by_family[rec.loop_family].append(_to_observation(rec))
        scores: Scores = [
            score_family(f, obs, now, self.cfg) for f, obs in by_family.items()
        ]

        if not any(by_family.values()):
            # Nothing in the window: distinguish "stale" from "never any
            # evidence" without inventing a score (handoff §5, §7).
            old = await self.repo.latest_observation_before(user_id, since, floor)
            if old is not None:
                scores = [
                    score_family(old.loop_family, [_to_observation(old)], now, self.cfg)
                ]
        return scores, _analysis_status(window.sources, now, self.pending_timeout)

    def _assemble(
        self,
        scores: Scores,
        *,
        now: datetime,
        snapshot_id_: str,
        analysis_status: AnalysisStatus,
        motif_session: Optional[MotifSession],
        previous: Optional[SnapshotV11],
    ) -> SnapshotV11:
        try:
            return build_snapshot(
                scores,
                now=now,
                cfg=self.cfg,
                content=self.content,
                snapshot_id=snapshot_id_,
                generated_at=now,
                analysis_status=analysis_status,
                motif_session=motif_session,
                previous=previous,
            )
        except (KeyError, ValueError) as exc:
            # Invalid data is never coerced into an emotional label (§14).
            logger.error("rr-1.1 snapshot contract fault: %s", exc)
            raise InternalServerError("Pattern snapshot contract fault") from exc

    async def build(
        self,
        user_id: str,
        *,
        now: Optional[datetime] = None,
        motif_session: Optional[MotifSession] = None,
        previous: Optional[SnapshotV11] = None,
        analysis_status: Optional[AnalysisStatus] = None,
    ) -> SnapshotV11:
        """Unpublished snapshot from the evidence as of ``now``."""
        now = now or datetime.now(timezone.utc)
        scores, derived_status = await self._evaluate(user_id, now)
        return self._assemble(
            scores,
            now=now,
            snapshot_id_=f"snap_{uuid.uuid4().hex}",
            analysis_status=analysis_status or derived_status,
            motif_session=motif_session,
            previous=previous,
        )

    # ── publish ───────────────────────────────────────────────────────────

    async def current(
        self,
        user_id: str,
        *,
        now: Optional[datetime] = None,
        motif_session: Optional[MotifSession] = None,
    ) -> SnapshotV11:
        """The user's current published snapshot, publishing one if the
        evidence changed. Retries when a concurrent publisher wins."""
        if self.snapshots is None:
            raise RuntimeError("PatternSnapshotService.current needs a snapshot repo")
        now = now or datetime.now(timezone.utc)

        for _ in range(_MAX_PUBLISH_ATTEMPTS):
            # The raw pointer, so an invalidated one (evidence was deleted)
            # still chains the next version and fences older publishers.
            pointer = await self.snapshots.get_pointer(user_id)
            stored = pointer.snapshot if pointer else None
            scores, analysis = await self._evaluate(user_id, now)
            previous = stored.snapshot if stored else None
            candidate = self._assemble(
                scores,
                now=now,
                snapshot_id_=_UNPUBLISHED_ID,
                analysis_status=analysis,
                motif_session=None,
                previous=previous,
            )
            digest = content_hash(candidate, self.content.version)
            invalidated = pointer is not None and pointer.invalidated
            if stored is not None and not invalidated and stored.content_hash == digest:
                return self._overlay(stored.snapshot, motif_session, analysis)

            published = PublishedSnapshot(
                snapshot=candidate.model_copy(
                    update={
                        "snapshot_id": snapshot_id(
                            user_id, previous.snapshot_id if previous else None, digest
                        )
                    }
                ),
                content_hash=digest,
                version=(pointer.version if pointer else 0) + 1,
                previous_snapshot_id=previous.snapshot_id if previous else None,
            )
            expected = pointer.version if pointer else None
            if await self.snapshots.publish(
                user_id, published, expected_version=expected
            ):
                logger.info(
                    "rr-1.1 snapshot published id=%s version=%d status=%s loops=%d",
                    published.snapshot.snapshot_id,
                    published.version,
                    published.snapshot.status,
                    len(published.snapshot.loops),
                )
                return self._overlay(published.snapshot, motif_session, analysis)
            logger.info("rr-1.1 snapshot publish lost a race; re-reading")

        raise InternalServerError("Pattern snapshot is being updated; retry")

    @staticmethod
    def _overlay(
        snapshot: SnapshotV11,
        motif_session: Optional[MotifSession],
        analysis_status: AnalysisStatus,
    ) -> SnapshotV11:
        return snapshot.model_copy(
            update={"motif_session": motif_session, "analysis_status": analysis_status}
        )
