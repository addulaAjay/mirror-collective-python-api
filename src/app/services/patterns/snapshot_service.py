"""Build a user's rr-1.1 snapshot from stored observations (handoff §5–§7).

Reads the scoring window (current + baseline) from the observation store,
drops observations below the confidence floor, scores every family and
publishes an immutable snapshot. Persisting snapshots and caching are the
publish stage's job (B5); this service is the pure read → score → build step.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

from ...models.pattern_observation import ObservationRecord
from ...repositories.pattern_observation_repo import PatternObservationRepo
from .config import FAMILIES, ScoringConfig, load_scoring_config
from .content import PatternContent, load_content
from .contract import AnalysisStatus, LoopFamily, MotifSession, SnapshotV11
from .scorer import Observation, score_family
from .snapshot_builder import build_snapshot


def _to_observation(rec: ObservationRecord) -> Observation:
    return Observation(
        family=rec.loop_family,
        observed_at=rec.observed_at,
        raw_level=rec.raw_level,
        pattern_tags=tuple(rec.pattern_tags),
    )


class PatternSnapshotService:
    def __init__(
        self,
        repo: PatternObservationRepo,
        cfg: Optional[ScoringConfig] = None,
        content: Optional[PatternContent] = None,
    ):
        self.repo = repo
        self.cfg = cfg or load_scoring_config()
        self.content = content or load_content()

    async def build(
        self,
        user_id: str,
        *,
        now: Optional[datetime] = None,
        motif_session: Optional[MotifSession] = None,
        previous: Optional[SnapshotV11] = None,
        analysis_status: AnalysisStatus = "complete",
    ) -> SnapshotV11:
        now = now or datetime.now(timezone.utc)
        since = now - timedelta(days=2 * self.cfg.window_days)
        records = await self.repo.list_active_since(user_id, since)

        by_family: Dict[LoopFamily, List[Observation]] = {f: [] for f in FAMILIES}
        floor = self.cfg.min_confidence - 1e-9
        for rec in records:
            if rec.confidence >= floor and rec.observed_at <= now:
                by_family[rec.loop_family].append(_to_observation(rec))

        scores = [score_family(f, obs, now, self.cfg) for f, obs in by_family.items()]
        return build_snapshot(
            scores,
            now=now,
            cfg=self.cfg,
            content=self.content,
            snapshot_id=f"snap_{uuid.uuid4().hex}",
            generated_at=now,
            analysis_status=analysis_status,
            motif_session=motif_session,
            previous=previous,
        )
