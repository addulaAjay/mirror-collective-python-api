"""Deterministic pattern scoring (handoff §5).

Pure functions: no I/O, no clock reads. The language model extracts
observations; this module does all arithmetic. Unrounded values drive every
decision; callers round only what they return to clients.

Per family:
  t          = latest accepted observation time
  current    = (t − W, t]           baseline = (t − 2W, t − W]
  daily      = latest observation per UTC day inside a window
  r_i        = 2^(−age_days / half_life), age measured from the window's end
  x_i        = raw_level / max_level
  M          = Σ r_i·x_i / Σ r_i
  F          = floor + (1 − floor) · min(n / full_days, 1)
  score      = M · F
  trend      = needs ≥ min_days in BOTH windows; delta = current − baseline
               rising ≥ +threshold, softening ≤ −threshold, else steady
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from .config import FAMILIES, ScoringConfig
from .contract import IntensityLabel, LoopFamily, TrendState, TrendStatus

# Tolerance for threshold comparisons so 0.7 − 0.6 (0.0999…98) counts as 0.10.
_EPS = 1e-9
_DAY = timedelta(days=1)


@dataclass(frozen=True)
class Observation:
    """One accepted observation (confidence already gated by the extractor)."""

    family: str
    observed_at: datetime  # timezone-aware
    raw_level: int
    pattern_tags: Tuple[str, ...] = ()


@dataclass(frozen=True)
class FamilyScore:
    family: LoopFamily
    current_score: float
    current_days: int
    baseline_score: Optional[float]
    baseline_days: int
    trend_delta: Optional[float]
    trend_state: Optional[TrendState]
    trend_status: TrendStatus
    intensity_label: IntensityLabel
    last_seen: datetime
    pattern_tags: Tuple[str, ...]  # from the latest observation
    agency_low: bool
    stale: bool
    active: bool


def classify_trend(delta: float, cfg: ScoringConfig) -> TrendState:
    if delta >= cfg.trend_threshold - _EPS:
        return "rising"
    if delta <= -cfg.trend_threshold + _EPS:
        return "softening"
    return "steady"


def intensity_label(score: float, cfg: ScoringConfig) -> IntensityLabel:
    if score >= cfg.band_high - _EPS:
        return "high"
    if score >= cfg.band_medium - _EPS:
        return "medium"
    return "low"


def _utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        raise ValueError("observation timestamps must be timezone-aware")
    return dt.astimezone(timezone.utc)


def _latest_per_day(
    observations: Iterable[Observation], start: datetime, end: datetime
) -> List[Observation]:
    """Latest observation per UTC day within (start, end]."""
    by_day: Dict[date, Observation] = {}
    for o in observations:
        at = _utc(o.observed_at)
        if not (start < at <= end):
            continue
        day = at.date()
        kept = by_day.get(day)
        if kept is None or at > _utc(kept.observed_at):
            by_day[day] = o
    return list(by_day.values())


def _window_score(
    daily: Sequence[Observation], end: datetime, cfg: ScoringConfig
) -> Optional[float]:
    if not daily:
        return None
    weighted = 0.0
    weights = 0.0
    for o in daily:
        age_days = (end - _utc(o.observed_at)) / _DAY
        r = 2 ** (-age_days / cfg.recency_half_life_days)
        weighted += r * (o.raw_level / cfg.max_level)
        weights += r
    mean = weighted / weights
    n = len(daily)
    frequency = cfg.frequency_floor + (1 - cfg.frequency_floor) * min(
        n / cfg.frequency_full_days, 1.0
    )
    return mean * frequency


def score_family(
    family: LoopFamily,
    observations: Iterable[Observation],
    now: datetime,
    cfg: ScoringConfig,
) -> Optional[FamilyScore]:
    """Score one family. Returns None when it has no observations at all."""
    own = [o for o in observations if o.family == family]
    if not own:
        return None

    latest = max(own, key=lambda o: _utc(o.observed_at))
    t = _utc(latest.observed_at)
    window = timedelta(days=cfg.window_days)

    current_daily = _latest_per_day(own, t - window, t)
    baseline_daily = _latest_per_day(own, t - 2 * window, t - window)
    current = _window_score(current_daily, t, cfg)
    baseline = _window_score(baseline_daily, t - window, cfg)
    assert current is not None  # t itself is in the current window

    has_trend = (
        len(current_daily) >= cfg.min_days_for_trend
        and len(baseline_daily) >= cfg.min_days_for_trend
    )
    delta = (current - baseline) if (has_trend and baseline is not None) else None
    trend_status: TrendStatus = (
        "available" if delta is not None else "insufficient_history"
    )

    agency_low = family == "agency" and cfg.agency_low_tag in latest.pattern_tags
    stale = _utc(now) - t > timedelta(days=cfg.freshness_days)
    active = not stale and (current >= cfg.active_floor - _EPS or agency_low)

    return FamilyScore(
        family=family,
        current_score=current,
        current_days=len(current_daily),
        baseline_score=baseline if has_trend else None,
        baseline_days=len(baseline_daily),
        trend_delta=delta,
        trend_state=classify_trend(delta, cfg) if delta is not None else None,
        trend_status=trend_status,
        intensity_label=intensity_label(current, cfg),
        last_seen=t,
        pattern_tags=tuple(latest.pattern_tags),
        agency_low=agency_low,
        stale=stale,
        active=active,
    )


def rank_active(
    scores: Iterable[Optional[FamilyScore]], limit: Optional[int] = None
) -> List[FamilyScore]:
    """Active families: intensity desc, then last_seen desc, then family asc."""
    active = [s for s in scores if s is not None and s.active]
    active.sort(key=lambda s: s.family)
    active.sort(key=lambda s: s.last_seen, reverse=True)
    active.sort(key=lambda s: s.current_score, reverse=True)
    cap = len(FAMILIES) if limit is None else limit
    return active[:cap]
