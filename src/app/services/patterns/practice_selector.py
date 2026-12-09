"""rr-1.1 practice selection (handoff §11). Pure functions.

Selection order for a family the user picked from the server snapshot:

  1. resolve the pool from family × trend (null trend = building history);
     rising/steady agency with ``agency_low`` uses the agency-low pool (A2)
  2. safety exclusions: ``no_breathwork`` and the user's ``disallow_types``;
     nothing left → ``no_eligible_practice`` (never cross families)
  3. family cooldown from the family's last accepted completion →
     ``cooldown_active`` with ``next_eligible_at``
  4. rank: decayed helpfulness votes − recent-use penalty; ties by pool order

Completions and votes only feed this ranking. They never touch loop scores
(handoff §5).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import FrozenSet, Literal, Optional, Sequence, Union

from .practice_config import CatalogPractice, PracticeConfig

UnavailableReason = Literal["cooldown_active", "no_eligible_practice"]
_TRENDS = ("rising", "steady", "softening")
_SECONDS_PER_DAY = 86400.0


@dataclass(frozen=True)
class PracticeView:
    """A catalog practice with its id, as returned to the app."""

    id: str
    title: str
    type: str
    duration_sec: int
    steps: tuple

    @classmethod
    def of(cls, practice_id: str, p: CatalogPractice) -> "PracticeView":
        return cls(practice_id, p.title, p.type, p.duration_sec, tuple(p.steps))


@dataclass(frozen=True)
class CompletionView:
    """What ranking and cooldown need from an accepted completion."""

    practice_id: str
    loop_family: str
    completed_at: datetime
    helpful: Optional[bool]


@dataclass(frozen=True)
class SafetyPrefs:
    no_breathwork: bool = False
    disallow_types: FrozenSet[str] = frozenset()


@dataclass(frozen=True)
class Selected:
    practice: PracticeView
    pool: str
    score: float


@dataclass(frozen=True)
class Unavailable:
    reason: UnavailableReason
    next_eligible_at: Optional[datetime]


Selection = Union[Selected, Unavailable]


def resolve_pool(
    cfg: PracticeConfig, family: str, trend_state: Optional[str], *, agency_low: bool
) -> str:
    """Pool name for the §11 matrix. Raises KeyError on unknown family/trend."""
    row = cfg.families[family]
    if trend_state is None:
        return row.building_history
    if trend_state not in _TRENDS:
        raise KeyError(f"unknown trend {trend_state!r}")
    if family == "agency" and agency_low and trend_state in ("rising", "steady"):
        return cfg.agency_low_pool
    pool: str = getattr(row, trend_state)
    return pool


def _is_safe(p: CatalogPractice, prefs: SafetyPrefs) -> bool:
    if prefs.no_breathwork and p.breath:
        return False
    return p.type not in prefs.disallow_types


def _cooldown_until(
    cfg: PracticeConfig,
    family: str,
    completions: Sequence[CompletionView],
    now: datetime,
) -> Optional[datetime]:
    family_done = [c.completed_at for c in completions if c.loop_family == family]
    if not family_done:
        return None
    until = max(family_done) + timedelta(hours=cfg.families[family].cooldown_hours)
    return until if until > now else None


def rank_score(
    cfg: PracticeConfig,
    practice_id: str,
    completions: Sequence[CompletionView],
    now: datetime,
) -> float:
    """Σ ±w·2^(−age/half_life) over the latest vote on each completion of the
    practice, minus the recent-use penalty once if used in the window.
    Time-of-day is disabled in rr-1.1 and contributes zero."""
    r = cfg.ranking
    own = [c for c in completions if c.practice_id == practice_id]
    score = 0.0
    for c in own:
        if c.helpful is None:
            continue
        age_days = max((now - c.completed_at).total_seconds(), 0.0) / _SECONDS_PER_DAY
        sign = 1.0 if c.helpful else -1.0
        score += sign * r.vote_weight * 2 ** (-age_days / r.vote_half_life_days)
    window_start = now - timedelta(days=r.recent_use_days)
    if any(window_start < c.completed_at <= now for c in own):
        score -= r.recent_use_penalty
    return score


def select_practice(
    cfg: PracticeConfig,
    *,
    family: str,
    trend_state: Optional[str],
    agency_low: bool,
    prefs: SafetyPrefs,
    completions: Sequence[CompletionView],
    now: datetime,
) -> Selection:
    pool = resolve_pool(cfg, family, trend_state, agency_low=agency_low)
    eligible = [pid for pid in cfg.pools[pool] if _is_safe(cfg.catalog[pid], prefs)]
    if not eligible:
        return Unavailable("no_eligible_practice", None)

    until = _cooldown_until(cfg, family, completions, now)
    if until is not None:
        return Unavailable("cooldown_active", until)

    # max() keeps the first of equal scores, i.e. pool order breaks ties.
    scored = [(rank_score(cfg, pid, completions, now), pid) for pid in eligible]
    best_score, best_id = max(scored, key=lambda s: s[0])
    return Selected(PracticeView.of(best_id, cfg.catalog[best_id]), pool, best_score)
