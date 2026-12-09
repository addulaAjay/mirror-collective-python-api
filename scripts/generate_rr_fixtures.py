"""Generate the shared rr-1.1 snapshot fixtures from the real scorer.

    python -m scripts.generate_rr_fixtures

Writes contracts/rr-1.1/fixtures/<name>.json. The app copies these files for
its mock client and tests; tests/test_pattern_snapshot_contract.py fails if a
committed file drifts from this generator.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Dict, List, cast

from src.app.services.patterns.config import load_scoring_config
from src.app.services.patterns.content import load_content
from src.app.services.patterns.contract import AnalysisStatus, LoopFamily, MotifSession
from src.app.services.patterns.scorer import Observation, score_family
from src.app.services.patterns.snapshot_builder import build_snapshot

FIXTURES_DIR = Path(__file__).resolve().parents[1] / "contracts" / "rr-1.1" / "fixtures"

UTC = timezone.utc
NOW = datetime(2026, 9, 28, 12, 0, tzinfo=UTC)
FAMILIES: List[LoopFamily] = [
    "pressure",
    "overwhelm",
    "grief",
    "self_silencing",
    "agency",
    "transition",
]
MOTIF = MotifSession(
    id="motif_demo_01",
    motif_id="pyramid",
    expires_at=NOW + timedelta(hours=23, minutes=55),
)


def _o(family: str, day: int, level: int, tags=()) -> Observation:
    return Observation(
        family=family,
        observed_at=datetime(2026, 9, day, 12, 0, tzinfo=UTC),
        raw_level=level,
        pattern_tags=tuple(tags),
    )


def _history(
    family: str, baseline: List[int], current: List[int], tags=()
) -> List[Observation]:
    """Baseline levels on Sep 18.., current levels on Sep 26.. (last one gets tags)."""
    out = [_o(family, 18 + i, lvl) for i, lvl in enumerate(baseline)]
    for i, lvl in enumerate(current):
        last = i == len(current) - 1
        out.append(_o(family, 28 - (len(current) - 1) + i, lvl, tags if last else ()))
    return out


@dataclass(frozen=True)
class Case:
    """Inputs for one fixture. Also replayed through real storage and
    GET /echo/snapshot by tests/test_echo_snapshot_routes.py."""

    observations: List[Observation]
    now: datetime = NOW
    analysis_status: str = "complete"
    motif: bool = True


def _snapshot(name: str, case: Case) -> dict:
    cfg = load_scoring_config()
    scores = [
        score_family(f, case.observations, now=case.now, cfg=cfg) for f in FAMILIES
    ]
    snap = build_snapshot(
        scores,
        now=case.now,
        cfg=cfg,
        content=load_content(),
        snapshot_id=f"snap_{name}",
        generated_at=case.now + timedelta(seconds=2),
        analysis_status=cast(AnalysisStatus, case.analysis_status),
        motif_session=MOTIF if case.motif else None,
        previous=None,
    )
    return json.loads(snap.model_dump_json())


CASES: Dict[str, Callable[[], Case]] = {
    # Handoff §6: overwhelm 0.75 vs 0.50 → rising, high.
    "section6_rising_high": lambda: Case(
        _history(
            "overwhelm", [2, 2, 2], [3, 3, 3], tags=["overload", "competing_demands"]
        ),
    ),
    # Handoff §6 last paragraph / Maya's first visit: one level-3 observation.
    "first_observation": lambda: Case(
        _history("overwhelm", [], [3], tags=["overload", "competing_demands"]),
    ),
    # Four loops: Signature/Moment show the top 3, Map all 4. One of each
    # trend kind incl. Building history and
    # a high-intensity softening loop.
    "four_mixed": lambda: Case(
        _history("overwhelm", [2, 2, 2], [3, 3, 3])
        + _history("pressure", [2, 2], [2, 2])
        + _history("grief", [4, 4, 4], [3, 3, 3])
        + _history("transition", [], [2]),
    ),
    # Map shows up to six.
    "six_families": lambda: Case(
        _history("pressure", [1, 1], [3, 3])
        + _history("overwhelm", [2, 2, 2], [3, 3, 3])
        + _history("grief", [4, 4, 4], [3, 3, 3])
        + _history("self_silencing", [2, 2], [2, 2])
        + _history("agency", [], [2])
        + _history("transition", [3, 3], [2, 2]),
    ),
    # Constrained agency: active despite score 0.
    "agency_low": lambda: Case(_history("agency", [], [0], tags=["agency_low"])),
    # No accepted language evidence yet (quiz alone never creates loops).
    "insufficient_evidence": lambda: Case([]),
    # Evidence exists but is older than 7 days.
    "stale": lambda: Case(
        _history("overwhelm", [], [3, 3]),
        now=NOW + timedelta(days=9),
        motif=False,
    ),
    # Fresh but weak evidence: ready with no loops ("no_active" message).
    "no_active": lambda: Case(_history("overwhelm", [], [1])),
    # Extraction still running; last valid loops kept.
    "analysis_pending": lambda: Case(
        _history("overwhelm", [], [3]), analysis_status="pending"
    ),
}


def build_all() -> Dict[str, dict]:
    return {name: _snapshot(name, make()) for name, make in CASES.items()}


def main() -> None:
    FIXTURES_DIR.mkdir(parents=True, exist_ok=True)
    for name, payload in build_all().items():
        path = FIXTURES_DIR / f"{name}.json"
        path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
        print(f"wrote {path.relative_to(FIXTURES_DIR.parents[2])}")


if __name__ == "__main__":
    main()
