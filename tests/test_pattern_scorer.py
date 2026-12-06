# mypy: disable-error-code="union-attr"
# (score_family returns Optional; a None here fails the test anyway.)
"""Scorer for Reflection Room V1.1 (handoff §5–6, acceptance cases §16).

The handoff's numeric fixture is the contract: if a value here changes, the
handoff and ``scoring.rr-1.1.yaml`` must change with it.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import List

import pytest

from src.app.services.patterns.config import FAMILIES, load_scoring_config
from src.app.services.patterns.contract import LoopFamily
from src.app.services.patterns.scorer import (
    Observation,
    classify_trend,
    rank_active,
    score_family,
)

UTC = timezone.utc
T = datetime(2026, 9, 28, 12, 0, tzinfo=UTC)  # handoff §6 evaluation time
CFG = load_scoring_config()


def obs(day: int, level: int, family: str = "overwhelm", tags=(), hour: int = 12):
    return Observation(
        family=family,
        observed_at=datetime(2026, 9, day, hour, 0, tzinfo=UTC),
        raw_level=level,
        pattern_tags=tuple(tags),
    )


# ── §6 worked example ─────────────────────────────────────────────────────


def test_handoff_section6_fixture_rising_high():
    history = [obs(18, 2), obs(19, 2), obs(20, 2), obs(26, 3), obs(27, 3), obs(28, 3)]
    s = score_family("overwhelm", history, now=T, cfg=CFG)
    assert s.current_score == pytest.approx(0.75)
    assert s.baseline_score == pytest.approx(0.50)
    assert s.trend_delta == pytest.approx(0.25)
    assert s.trend_state == "rising"
    assert s.trend_status == "available"
    assert s.intensity_label == "high"
    assert s.active is True
    assert (s.current_days, s.baseline_days) == (3, 3)
    assert s.last_seen == T


def test_first_observation_is_medium_with_null_trend():
    s = score_family("overwhelm", [obs(28, 3)], now=T, cfg=CFG)
    assert s.current_score == pytest.approx(0.75 * (0.8 + 0.2 / 3))  # 0.65
    assert s.current_score == pytest.approx(0.65)
    assert s.intensity_label == "medium"
    assert s.trend_state is None
    assert s.trend_status == "insufficient_history"
    assert s.baseline_score is None
    assert s.active is True


# ── trend ─────────────────────────────────────────────────────────────────


def test_needs_two_days_in_both_windows_for_trend():
    # Baseline has only one observed day.
    s = score_family("overwhelm", [obs(19, 2), obs(26, 3), obs(28, 3)], now=T, cfg=CFG)
    assert s.trend_state is None
    assert s.trend_status == "insufficient_history"


def test_softening_when_delta_at_most_minus_threshold():
    history = [obs(19, 4), obs(20, 4), obs(27, 2), obs(28, 2)]
    s = score_family("overwhelm", history, now=T, cfg=CFG)
    assert s.trend_state == "softening"


def test_high_intensity_can_still_be_softening():
    # Strong but easing: baseline 4s, current 3s → current 0.75×0.933 = 0.70 (high).
    history = [obs(18, 4), obs(19, 4), obs(20, 4), obs(26, 3), obs(27, 3), obs(28, 3)]
    s = score_family("overwhelm", history, now=T, cfg=CFG)
    assert s.intensity_label == "high"
    assert s.trend_state == "softening"


def test_steady_inside_threshold():
    history = [obs(19, 2), obs(20, 2), obs(27, 2), obs(28, 2)]
    s = score_family("overwhelm", history, now=T, cfg=CFG)
    assert s.trend_delta == pytest.approx(0.0)
    assert s.trend_state == "steady"


def test_exact_threshold_counts_despite_float_error():
    # 0.7 - 0.6 == 0.09999999999999998 in binary floating point.
    assert classify_trend(0.7 - 0.6, CFG) == "rising"
    assert classify_trend(-(0.7 - 0.6), CFG) == "softening"
    assert classify_trend(0.0999, CFG) == "steady"


# ── evidence handling ─────────────────────────────────────────────────────


def test_latest_observation_per_utc_day_wins():
    # Two turns on the same day must not double the frequency.
    history = [obs(28, 1, hour=8), obs(28, 3, hour=11)]
    s = score_family("overwhelm", history, now=T, cfg=CFG)
    assert s.current_days == 1
    assert s.current_score == pytest.approx(0.75 * (0.8 + 0.2 / 3))


def test_explicit_zero_level_participates():
    history = [obs(27, 4), obs(28, 0)]
    s = score_family("overwhelm", history, now=T, cfg=CFG)
    assert 0 < s.current_score < 1.0  # zero pulled the mean down, wasn't ignored
    assert s.current_days == 2


def test_recency_weights_newer_days_more():
    newer_high = score_family("overwhelm", [obs(22, 1), obs(28, 4)], now=T, cfg=CFG)
    older_high = score_family("overwhelm", [obs(22, 4), obs(28, 1)], now=T, cfg=CFG)
    assert newer_high.current_score > older_high.current_score


def test_observations_outside_both_windows_are_ignored():
    history = [obs(1, 4), obs(28, 3)]  # Sep 1 is >14 days before t
    s = score_family("overwhelm", history, now=T, cfg=CFG)
    assert s.current_days == 1
    assert s.baseline_days == 0


def test_no_observations_returns_none():
    assert score_family("overwhelm", [], now=T, cfg=CFG) is None


def test_other_families_are_ignored():
    s = score_family("grief", [obs(28, 3, family="overwhelm")], now=T, cfg=CFG)
    assert s is None


# ── active / stale ────────────────────────────────────────────────────────


def test_below_active_floor_is_inactive():
    s = score_family("overwhelm", [obs(28, 1)], now=T, cfg=CFG)  # 0.25×0.867 = 0.217
    assert s.active is False
    assert s.stale is False


def test_stale_after_seven_days_without_evidence():
    s = score_family(
        "overwhelm", [obs(26, 3), obs(27, 3)], now=T + timedelta(days=8), cfg=CFG
    )
    assert s.stale is True
    assert s.active is False
    # Time away is not evidence: the score is not lowered.
    fresh = score_family("overwhelm", [obs(26, 3), obs(27, 3)], now=T, cfg=CFG)
    assert s.current_score == pytest.approx(fresh.current_score)


def test_agency_low_tag_keeps_low_agency_active():
    s = score_family(
        "agency", [obs(28, 0, family="agency", tags=["agency_low"])], now=T, cfg=CFG
    )
    assert s.current_score == pytest.approx(0.0)
    assert s.agency_low is True
    assert s.active is True


def test_agency_low_only_counts_on_latest_observation():
    history = [
        obs(27, 0, family="agency", tags=["agency_low"]),
        obs(28, 1, family="agency"),
    ]
    s = score_family("agency", history, now=T, cfg=CFG)
    assert s.agency_low is False


# ── ranking ───────────────────────────────────────────────────────────────


def test_ranking_intensity_then_last_seen_then_family():
    scores = [
        score_family("grief", [obs(28, 3, family="grief")], now=T, cfg=CFG),
        score_family("pressure", [obs(27, 3, family="pressure")], now=T, cfg=CFG),
        score_family("agency", [obs(28, 3, family="agency")], now=T, cfg=CFG),
        score_family("overwhelm", [obs(28, 4)], now=T, cfg=CFG),
        score_family("transition", [obs(28, 1, family="transition")], now=T, cfg=CFG),
    ]
    ranked = rank_active(scores)
    # transition is below the active floor and is dropped.
    assert [s.family for s in ranked] == ["overwhelm", "agency", "grief", "pressure"]


def test_ranking_caps_at_six():
    fams: List[LoopFamily] = list(FAMILIES)
    scores = [score_family(f, [obs(28, 3, family=f)], now=T, cfg=CFG) for f in fams]
    assert len(rank_active(scores)) == 6
    assert len(rank_active(scores, limit=3)) == 3


def test_config_matches_handoff_defaults():
    assert CFG.version == "rr-1.1"
    assert CFG.window_days == 7
    assert CFG.trend_threshold == pytest.approx(0.10)
    assert (CFG.band_medium, CFG.band_high) == (
        pytest.approx(0.40),
        pytest.approx(0.70),
    )
    assert CFG.active_floor == pytest.approx(0.25)
