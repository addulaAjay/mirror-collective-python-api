# mypy: disable-error-code="union-attr"
"""Snapshot contract rr-1.1 (handoff §7, §14) and the shared fixtures.

The JSON files in contracts/rr-1.1/fixtures/ are consumed by the app's mock
client and tests. They are generated from the real scorer + builder; this
test fails if a committed fixture drifts from what the backend produces.
Regenerate with:  python -m scripts.generate_rr_fixtures
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any, Dict, List

import pytest

from scripts.generate_rr_fixtures import FIXTURES_DIR, build_all
from src.app.services.patterns.config import FAMILIES, load_scoring_config
from src.app.services.patterns.content import load_content
from src.app.services.patterns.contract import LoopFamily, SnapshotV11
from src.app.services.patterns.scorer import score_family
from src.app.services.patterns.snapshot_builder import build_snapshot
from tests.test_pattern_scorer import T, obs

CFG = load_scoring_config()
CONTENT = load_content()
FIXTURES = build_all()


def _snap(scores, **kw: Any):
    defaults: Dict[str, Any] = dict(
        snapshot_id="snap_test",
        generated_at=T + timedelta(seconds=2),
        analysis_status="complete",
        motif_session=None,
        previous=None,
    )
    defaults.update(kw)
    return build_snapshot(scores, now=T, cfg=CFG, content=CONTENT, **defaults)


def test_section6_snapshot_matches_handoff_example():
    history = [
        obs(18, 2),
        obs(19, 2),
        obs(20, 2),
        obs(26, 3),
        obs(27, 3),
        obs(28, 3, tags=["overload", "competing_demands"]),
    ]
    snap = _snap([score_family("overwhelm", history, now=T, cfg=CFG)])
    assert snap.status == "ready"
    assert snap.config_version == "rr-1.1"
    assert snap.observed_through == T
    (loop,) = snap.loops
    assert loop.loop_family == "overwhelm"
    assert loop.trend_state == "rising"
    assert loop.trend_status == "available"
    assert loop.intensity_score == 0.75
    assert loop.intensity_label == "high"
    assert loop.icon_key == "water_droplet"
    assert (
        loop.reflection_line
        == "Everything feels like too much at once—start with one breath."
    )
    assert loop.action_label == "Ease Overwhelm"
    assert loop.pattern_tags == ["overload", "competing_demands"]
    assert loop.scoring_context is None  # developer view only


def test_developer_view_includes_scoring_context():
    history = [obs(18, 2), obs(19, 2), obs(20, 2), obs(26, 3), obs(27, 3), obs(28, 3)]
    snap = _snap(
        [score_family("overwhelm", history, now=T, cfg=CFG)], include_scoring=True
    )
    ctx = snap.loops[0].scoring_context
    assert (ctx.current_days, ctx.baseline_days) == (3, 3)
    assert ctx.baseline_score == 0.5
    assert ctx.trend_delta == 0.25


def test_first_observation_is_building_history():
    snap = _snap([score_family("overwhelm", [obs(28, 3)], now=T, cfg=CFG)])
    loop = snap.loops[0]
    assert loop.trend_state is None
    assert loop.trend_status == "insufficient_history"
    assert loop.intensity_label == "medium"
    assert loop.reflection_line.startswith("This pattern is showing up")
    assert loop.action_label == "Ease Overwhelm"


def test_no_evidence_is_insufficient_evidence_with_empty_loops():
    snap = _snap([])
    assert snap.status == "insufficient_evidence"
    assert snap.loops == []
    assert snap.observed_through is None


def test_all_stale():
    s = score_family("grief", [obs(20, 3, family="grief")], now=T, cfg=CFG)
    snap = build_snapshot(
        [s],
        now=T,
        cfg=CFG,
        content=CONTENT,
        snapshot_id="x",
        generated_at=T,
        analysis_status="complete",
        motif_session=None,
        previous=None,
    )
    assert s.stale
    assert snap.status == "stale"
    assert snap.loops == []


def test_fresh_but_weak_evidence_is_ready_with_no_loops():
    snap = _snap([score_family("overwhelm", [obs(28, 1)], now=T, cfg=CFG)])
    assert snap.status == "ready"
    assert snap.loops == []


def test_recently_changed_compares_with_previous_snapshot():
    history = [obs(18, 2), obs(19, 2), obs(20, 2), obs(26, 3), obs(27, 3), obs(28, 3)]
    score = score_family("overwhelm", history, now=T, cfg=CFG)
    first = _snap([score])
    assert first.loops[0].recently_changed is False  # nothing to compare with
    same = _snap([score], previous=first)
    assert same.loops[0].recently_changed is False
    earlier = _snap([score_family("overwhelm", [obs(28, 3)], now=T, cfg=CFG)])
    changed = _snap([score], previous=earlier)  # null → rising
    assert changed.loops[0].recently_changed is True


def test_loops_are_ranked_and_capped_at_six():
    fams: List[LoopFamily] = list(FAMILIES)
    scores = [
        score_family(f, [obs(28, 2 + (i % 3), family=f)], now=T, cfg=CFG)
        for i, f in enumerate(fams)
    ]
    snap = _snap(scores)
    assert len(snap.loops) == 6
    vals = [loop.intensity_score for loop in snap.loops]
    assert vals == sorted(vals, reverse=True)


def test_analysis_pending_keeps_loops():
    snap = _snap(
        [score_family("overwhelm", [obs(28, 3)], now=T, cfg=CFG)],
        analysis_status="pending",
    )
    assert snap.analysis_status == "pending"
    assert len(snap.loops) == 1


def test_rejects_null_trend_without_insufficient_history():
    payload = FIXTURES["section6_rising_high"]
    bad = json.loads(json.dumps(payload))
    bad["loops"][0]["trend_state"] = None  # status still "available"
    with pytest.raises(ValueError):
        SnapshotV11.model_validate(bad)


def test_rejects_unknown_family():
    bad = json.loads(json.dumps(FIXTURES["section6_rising_high"]))
    bad["loops"][0]["loop_family"] = "calm"
    with pytest.raises(ValueError):
        SnapshotV11.model_validate(bad)


@pytest.mark.parametrize("name", sorted(FIXTURES))
def test_committed_fixture_matches_generator(name):
    path = FIXTURES_DIR / f"{name}.json"
    assert path.exists(), f"missing {path}; run python -m scripts.generate_rr_fixtures"
    assert json.loads(path.read_text()) == FIXTURES[name]
    SnapshotV11.model_validate(FIXTURES[name])
