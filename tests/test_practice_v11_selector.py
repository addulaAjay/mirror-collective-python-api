"""rr-1.1 practice eligibility and ranking (handoff §11, §12).

Pure tests over the committed practice config: the complete family × trend
matrix (incl. the first-observed column and pools A2/G2), agency_low → A2,
breath exclusions, per-family cooldowns, ranking and typed unavailable reasons.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src.app.services.patterns.practice_config import (
    BREATH_PRACTICES,
    load_practice_config,
)
from src.app.services.patterns.practice_selector import (
    CompletionView,
    SafetyPrefs,
    Selected,
    Unavailable,
    rank_score,
    resolve_pool,
    select_practice,
)

UTC = timezone.utc
NOW = datetime(2026, 9, 28, 12, 0, tzinfo=UTC)
CFG = load_practice_config()
NO_PREFS = SafetyPrefs()


def _done(
    practice_id: str,
    family: str,
    hours_ago: float,
    helpful=None,
) -> CompletionView:
    return CompletionView(
        practice_id=practice_id,
        loop_family=family,
        completed_at=NOW - timedelta(hours=hours_ago),
        helpful=helpful,
    )


def _select(family, trend, *, agency_low=False, prefs=NO_PREFS, completions=()):
    return select_practice(
        CFG,
        family=family,
        trend_state=trend,
        agency_low=agency_low,
        prefs=prefs,
        completions=list(completions),
        now=NOW,
    )


# ── config ────────────────────────────────────────────────────────────────


class TestConfig:
    def test_catalog_has_all_17_practices_from_section_12(self):
        assert len(CFG.catalog) == 17

    def test_section_12_instruction_text_is_exact(self):
        p = CFG.catalog["breath_4_6"]
        assert (p.title, p.duration_sec) == ("Try a 2-min reset", 90)
        assert p.steps == ("Inhale for 4.", "Exhale for 6.", "Repeat three more times.")
        heart = CFG.catalog["heart_hand_breath"]
        assert heart.steps[-1] == "Whisper: 'I allow myself to soften'"
        assert CFG.catalog["timebox_10min"].duration_sec == 60

    def test_breath_tags_are_the_four_named_in_section_11(self):
        tagged = {pid for pid, p in CFG.catalog.items() if p.breath}
        assert (
            tagged
            == set(BREATH_PRACTICES)
            == {
                "breath_4_6",
                "breath_box_4",
                "heart_hand_breath",
                "posture_reset",
            }
        )

    def test_cooldowns(self):
        hours = {f: row.cooldown_hours for f, row in CFG.families.items()}
        assert hours == {
            "pressure": 12,
            "overwhelm": 12,
            "grief": 24,
            "self_silencing": 12,
            "agency": 12,
            "transition": 18,
        }

    def test_time_of_day_is_disabled(self):
        assert CFG.ranking.time_of_day_enabled is False


# ── matrix ────────────────────────────────────────────────────────────────

MATRIX = {
    # family: (rising, steady, softening, building_history)
    "pressure": ("P", "P", "P", "P"),
    "overwhelm": ("O", "O", "O", "O"),
    "grief": ("G1", "G1", "G2", "G1"),
    "self_silencing": ("S", "S", "S", "S"),
    "agency": ("A1", "A1", "A2", "A2"),
    "transition": ("T", "T", "T", "T"),
}


@pytest.mark.parametrize("family", sorted(MATRIX))
@pytest.mark.parametrize(
    "idx,trend", [(0, "rising"), (1, "steady"), (2, "softening"), (3, None)]
)
def test_all_18_pairs_plus_first_observed_resolve(family, idx, trend):
    assert resolve_pool(CFG, family, trend, agency_low=False) == MATRIX[family][idx]


@pytest.mark.parametrize("trend", ["rising", "steady"])
def test_agency_low_uses_a2_for_rising_and_steady(trend):
    assert resolve_pool(CFG, "agency", trend, agency_low=True) == "A2"


@pytest.mark.parametrize("trend", ["softening", None])
def test_agency_low_keeps_a2_elsewhere(trend):
    assert resolve_pool(CFG, "agency", trend, agency_low=True) == "A2"


def test_agency_low_ignored_for_other_families():
    assert resolve_pool(CFG, "pressure", "rising", agency_low=True) == "P"


@pytest.mark.parametrize("trend", ["rising", "steady"])
def test_grief_rising_steady_avoid_softening_prompt(trend):
    pool = CFG.pools[resolve_pool(CFG, "grief", trend, agency_low=False)]
    assert "name_what_softened" not in pool


def test_unknown_family_or_trend_raises():
    with pytest.raises(KeyError):
        resolve_pool(CFG, "joy", "rising", agency_low=False)
    with pytest.raises(KeyError):
        resolve_pool(CFG, "grief", "sideways", agency_low=False)


# ── selection ─────────────────────────────────────────────────────────────


def test_first_candidate_in_pool_order_wins_with_no_history():
    result = _select("pressure", "rising")
    assert isinstance(result, Selected)
    assert result.practice.id == "breath_4_6"
    assert result.pool == "P"


def test_selected_family_is_respected():
    result = _select("transition", None)
    assert isinstance(result, Selected)
    assert result.practice.id == "step_across_bridge"


def test_no_breathwork_excludes_breath_practices():
    prefs = SafetyPrefs(no_breathwork=True)
    result = _select("pressure", "rising", prefs=prefs)
    assert isinstance(result, Selected)
    assert result.practice.id == "reappraisal_alt_intent"
    grief = _select("grief", "softening", prefs=prefs)
    assert isinstance(grief, Selected)
    assert grief.practice.id == "name_what_softened"


def test_no_breathwork_excludes_posture_reset():
    prefs = SafetyPrefs(no_breathwork=True, disallow_types=frozenset({"cognitive"}))
    result = _select("agency", "softening", prefs=prefs)
    # A2 = key_door_list (cognitive), reappraisal_self_compassion (cognitive),
    # posture_reset (breath) → nothing left, never cross families.
    assert result == Unavailable("no_eligible_practice", None)


def test_disallow_types_filter():
    prefs = SafetyPrefs(disallow_types=frozenset({"breath"}))
    result = _select("overwhelm", "steady", prefs=prefs)
    assert isinstance(result, Selected)
    assert result.practice.id == "name_and_need"


def test_family_cooldown_blocks_with_next_eligible_at():
    done = _done("step_across_bridge", "transition", hours_ago=5)
    result = _select("transition", "rising", completions=[done])
    assert result == Unavailable(
        "cooldown_active", done.completed_at + timedelta(hours=18)
    )


def test_cooldown_uses_last_completion_of_the_family():
    older = _done("breath_4_6", "pressure", hours_ago=11)
    newer = _done("reappraisal_alt_intent", "pressure", hours_ago=2)
    result = _select("pressure", "rising", completions=[older, newer])
    assert isinstance(result, Unavailable)
    assert result.next_eligible_at == newer.completed_at + timedelta(hours=12)


def test_cooldown_expires_exactly_at_boundary():
    done = _done("heart_hand_breath", "grief", hours_ago=24)
    assert isinstance(_select("grief", "rising", completions=[done]), Selected)


def test_other_family_completion_does_not_cool_down():
    done = _done("reappraisal_self_compassion", "self_silencing", hours_ago=1)
    assert isinstance(_select("grief", "rising", completions=[done]), Selected)


def test_no_eligible_takes_precedence_over_cooldown():
    prefs = SafetyPrefs(no_breathwork=True, disallow_types=frozenset({"cognitive"}))
    done = _done("key_door_list", "agency", hours_ago=1)
    result = _select("agency", None, prefs=prefs, completions=[done])
    assert result == Unavailable("no_eligible_practice", None)


# ── ranking ───────────────────────────────────────────────────────────────


def test_helpful_vote_decays_with_21_day_half_life():
    done = _done("name_and_need", "overwhelm", hours_ago=21 * 24, helpful=True)
    assert rank_score(CFG, "name_and_need", [done], NOW) == pytest.approx(1.0)


def test_not_helpful_vote_is_negative_and_null_is_zero():
    down = _done("name_and_need", "overwhelm", hours_ago=24 * 30, helpful=False)
    null = _done("name_and_need", "overwhelm", hours_ago=24 * 30, helpful=None)
    expected = -2 * 2 ** (-30 / 21)
    assert rank_score(CFG, "name_and_need", [down, null], NOW) == pytest.approx(
        expected
    )


def test_recent_use_penalty_applied_once_within_7_days():
    a = _done("breath_box_4", "overwhelm", hours_ago=24)
    b = _done("breath_box_4", "overwhelm", hours_ago=48)
    assert rank_score(CFG, "breath_box_4", [a, b], NOW) == pytest.approx(-1.0)
    old = _done("breath_box_4", "overwhelm", hours_ago=24 * 8)
    assert rank_score(CFG, "breath_box_4", [old], NOW) == pytest.approx(0.0)


def test_votes_from_any_family_count_for_the_practice():
    done = _done("reappraisal_self_compassion", "grief", hours_ago=24 * 8, helpful=True)
    assert rank_score(CFG, "reappraisal_self_compassion", [done], NOW) > 0


def test_ranking_reorders_pool_after_cooldown():
    # Recently used + not helpful sinks breath_box_4 below name_and_need.
    done = _done("breath_box_4", "overwhelm", hours_ago=13, helpful=False)
    result = _select("overwhelm", "rising", completions=[done])
    assert isinstance(result, Selected)
    assert result.practice.id == "name_and_need"


def test_helpful_history_lifts_a_later_candidate():
    done = _done("boundary_prompt", "overwhelm", hours_ago=24 * 10, helpful=True)
    result = _select("overwhelm", "rising", completions=[done])
    assert isinstance(result, Selected)
    assert result.practice.id == "boundary_prompt"


def test_ties_break_by_pool_order():
    result = _select("agency", "softening", agency_low=True)
    assert isinstance(result, Selected)
    assert result.practice.id == "key_door_list"
