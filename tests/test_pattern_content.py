"""Content library for Reflection Room V1.1 (handoff §7, §10, §14)."""

from __future__ import annotations

import pytest

from src.app.services.patterns.config import FAMILIES
from src.app.services.patterns.content import load_content

C = load_content()
TRENDS = ("rising", "steady", "softening")


def test_version():
    assert C.version == "rr-1.1"


@pytest.mark.parametrize("family", FAMILIES)
@pytest.mark.parametrize("trend", TRENDS)
def test_all_18_pairs_resolve(family, trend):
    line, label = C.resolve(family, trend)
    assert line and label


@pytest.mark.parametrize("family", FAMILIES)
def test_first_observed_uses_neutral_line_and_family_label(family):
    line, label = C.resolve(family, None)
    assert line == (
        "This pattern is showing up in what you shared. "
        "More reflections will help show how it changes."
    )
    assert label == C.first_observed_labels[family]


def test_handoff_spot_checks():
    assert C.resolve("overwhelm", "rising") == (
        "Everything feels like too much at once—start with one breath.",
        "Ease Overwhelm",
    )
    assert C.resolve("pressure", "steady")[1] == "Reclaim Balance"
    assert (
        C.resolve("grief", "softening")[0]
        == "Something heavy is finally beginning to ease."
    )


def test_agency_softening_uses_v1_1_correction():
    line, label = C.resolve("agency", "softening")
    assert line == "A smaller next step may feel more manageable right now."
    assert label == "Support Agency"


def test_first_observed_labels_match_handoff_section7():
    assert C.first_observed_labels == {
        "pressure": "Ease Pressure",
        "overwhelm": "Ease Overwhelm",
        "grief": "Support Grief",
        "self_silencing": "Find Your Voice",
        "agency": "Choose a Small Step",
        "transition": "Find Your Next Step",
    }


def test_icon_keys_match_handoff_section10():
    assert C.icon_keys == {
        "pressure": "fire",
        "overwhelm": "water_droplet",
        "grief": "candle",
        "self_silencing": "feather",
        "agency": "zigzag_line",
        "transition": "spiral",
    }


def test_status_copy():
    assert C.messages["insufficient_evidence"] == (
        "Your map is taking shape. Share a reflection to begin noticing patterns."
    )
    assert C.messages["stale"] == "Share a new reflection to refresh your map."
    assert (
        C.messages["no_active"]
        == "No strong patterns to show from your recent reflections."
    )
    assert C.messages["practice_saved"] == "Practice saved. One small step taken."


def test_unknown_family_or_trend_rejected():
    with pytest.raises(KeyError):
        C.resolve("calm", "rising")
    with pytest.raises(KeyError):
        C.resolve("grief", "improving")
