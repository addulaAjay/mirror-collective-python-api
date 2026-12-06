"""Build an rr-1.1 snapshot from family scores (handoff §7, §14). Pure."""

from __future__ import annotations

from datetime import datetime
from typing import Dict, Iterable, Optional, Tuple

from .config import ScoringConfig
from .content import PatternContent
from .contract import (
    AnalysisStatus,
    LoopV11,
    MotifSession,
    ScoringContext,
    SnapshotStatus,
    SnapshotV11,
)
from .scorer import FamilyScore, rank_active

_DECIMALS = 2


def _round_opt(value: Optional[float]) -> Optional[float]:
    return None if value is None else round(value, _DECIMALS)


def _previous_state(
    previous: Optional[SnapshotV11],
) -> Optional[Dict[str, Optional[str]]]:
    if previous is None:
        return None
    return {loop.loop_family: loop.trend_state for loop in previous.loops}


def _recently_changed(
    score: FamilyScore, prev: Optional[Dict[str, Optional[str]]]
) -> bool:
    """Active flag or computed trend differs from the preceding state.

    Never means improvement by itself (handoff §7). With no preceding
    snapshot there is nothing to compare, so False.
    """
    if prev is None:
        return False
    if score.family not in prev:
        return True
    return prev[score.family] != score.trend_state


def _status(scores: Tuple[FamilyScore, ...], has_loops: bool) -> SnapshotStatus:
    if not scores:
        return "insufficient_evidence"
    if has_loops:
        return "ready"
    if all(s.stale for s in scores):
        return "stale"
    # Fresh evidence, none strong enough: ready with no loops; the app shows
    # the "no_active" message.
    return "ready"


def build_snapshot(
    scores: Iterable[Optional[FamilyScore]],
    *,
    now: datetime,
    cfg: ScoringConfig,
    content: PatternContent,
    snapshot_id: str,
    generated_at: datetime,
    analysis_status: AnalysisStatus,
    motif_session: Optional[MotifSession],
    previous: Optional[SnapshotV11],
    include_scoring: bool = False,
) -> SnapshotV11:
    present = tuple(s for s in scores if s is not None)
    ranked = rank_active(present, limit=cfg.max_map_families)
    prev = _previous_state(previous)

    loops = []
    for s in ranked:
        line, label = content.resolve(s.family, s.trend_state)
        loops.append(
            LoopV11(
                loop_family=s.family,
                trend_state=s.trend_state,
                trend_status=s.trend_status,
                intensity_score=round(s.current_score, _DECIMALS),
                intensity_label=s.intensity_label,
                last_seen=s.last_seen,
                recently_changed=_recently_changed(s, prev),
                icon_key=content.icon_keys[s.family],
                reflection_line=line,
                action_label=label,
                pattern_tags=list(s.pattern_tags),
                scoring_context=(
                    ScoringContext(
                        current_days=s.current_days,
                        baseline_days=s.baseline_days,
                        current_score=round(s.current_score, _DECIMALS),
                        baseline_score=_round_opt(s.baseline_score),
                        trend_delta=_round_opt(s.trend_delta),
                    )
                    if include_scoring
                    else None
                ),
            )
        )

    observed_through = max((s.last_seen for s in present), default=None)
    return SnapshotV11(
        snapshot_id=snapshot_id,
        config_version=cfg.version,
        generated_at=generated_at,
        observed_through=observed_through,
        status=_status(present, bool(loops)),
        analysis_status=analysis_status,
        motif_session=motif_session,
        loops=loops,
    )
