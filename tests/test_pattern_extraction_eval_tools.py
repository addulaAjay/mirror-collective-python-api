"""The eval checker and the opt-in live eval script gate."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Dict

import pytest

from src.app.services.patterns.extraction_eval import EvalCase, check_case
from src.app.services.patterns.extractor import ExtractionResult

ROOT = Path(__file__).resolve().parent.parent


def _case(required=None, allowed=None) -> EvalCase:
    return EvalCase.model_validate(
        {
            "id": "c",
            "category": "positive",
            "source_text": "x",
            "expect": {"required": required or {}, "allowed": allowed or {}},
        }
    )


def _result(levels: Dict[str, int], ok: bool = True) -> ExtractionResult:
    obs = tuple(
        type("O", (), {"loop_family": f, "raw_level": lvl})()
        for f, lvl in levels.items()
    )
    src = type("S", (), {"status": "complete" if ok else "error", "error_code": "x"})()
    return ExtractionResult(source=src, observations=obs, rejected=(), attempts=1)  # type: ignore[arg-type]


R = {"min": 2, "max": 3}


@pytest.mark.parametrize(
    "case, got, failures",
    [
        (_case(required={"grief": R}), {"grief": 2}, []),
        (_case(required={"grief": R}), {}, ["missing required grief"]),
        (_case(required={"grief": R}), {"grief": 4}, ["grief level 4 outside 2-3"]),
        (_case(), {"pressure": 1}, ["unexpected pressure (level 1)"]),
        (_case(allowed={"pressure": {"min": 0, "max": 0}}), {"pressure": 0}, []),
        (_case(allowed={"pressure": {"min": 0, "max": 0}}), {}, []),
        (
            _case(allowed={"pressure": {"min": 0, "max": 0}}),
            {"pressure": 2},
            ["pressure level 2 outside allowed 0-0"],
        ),
    ],
)
def test_check_case(case, got, failures):
    assert check_case(case, _result(got)) == failures


def test_failed_extraction_never_passes():
    assert check_case(_case(), _result({}, ok=False)) == ["extraction failed: x"]


def test_expectation_rejects_family_in_both_lists():
    with pytest.raises(ValueError):
        _case(required={"grief": R}, allowed={"grief": R})


def test_live_script_is_opt_in():
    env = {k: v for k, v in os.environ.items() if k != "RR_EXTRACTOR_LIVE_EVAL"}
    env["PYTHONPATH"] = str(ROOT)
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "eval_pattern_extractor.py")],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 2
    assert "RR_EXTRACTOR_LIVE_EVAL=1" in proc.stdout
