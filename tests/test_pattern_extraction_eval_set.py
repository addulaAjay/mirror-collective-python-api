"""Offline regression over the reviewed extractor eval set (handoff §4, §16).

Each case holds team-authored text, the reviewed expectation, and a raw
model response that is replayed through the real extractor (prompt building,
parsing, validation, record mapping), so a change to the validation rules
that would break a reviewed case fails here without a network call.

A response is either a live gpt-4o-mini recording
(``scripts/eval_pattern_extractor.py --record``) or, until one is recorded, a
hand-authored reference response labelled ``REFERENCE_MODEL``. Reference
responses deliberately include observations the deterministic rules must
reject (quoted speech, past/hypothetical, other people, low confidence,
context-only quotes). A prompt change must be re-recorded with the live
script.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest

from src.app.services.patterns.extraction_eval import (
    REFERENCE_MODEL,
    EvalCase,
    check_case,
    load_eval_set,
    replay_case,
)
from src.app.services.patterns.extractor import EXTRACTOR_VERSION

EVAL_SET = Path(__file__).parent / "fixtures" / "pattern_extraction_eval.rr-1.1.json"
CASES = load_eval_set(EVAL_SET).cases

REQUIRED_CATEGORIES = {
    "positive",
    "negative",
    "quoted",
    "negated",
    "historical",
    "hypothetical",
    "ambiguous",
    "agency_positive",
}
FAMILIES = {"pressure", "overwhelm", "grief", "self_silencing", "agency", "transition"}


def test_eval_set_covers_every_required_category():
    assert REQUIRED_CATEGORIES <= {c.category for c in CASES}


def test_every_family_has_a_positive_case():
    positives = Counter(
        family
        for c in CASES
        if c.category in ("positive", "agency_positive")
        for family in c.expect.required
    )
    assert FAMILIES <= set(positives), FAMILIES - set(positives)


def test_case_ids_are_unique():
    ids = [c.id for c in CASES]
    assert len(ids) == len(set(ids))


def test_every_case_has_a_recording_for_this_extractor_version():
    missing = [
        c.id
        for c in CASES
        if c.recorded is None or c.recorded.extractor_version != EXTRACTOR_VERSION
    ]
    assert missing == [], f"re-record with scripts/eval_pattern_extractor.py: {missing}"


def test_recordings_are_live_or_labelled_reference():
    models = {c.recorded.model for c in CASES if c.recorded is not None}
    assert models <= {REFERENCE_MODEL, "gpt-4o-mini"}, models


async def test_eval_set_exercises_every_rejection_rule():
    reasons = set()
    for case in CASES:
        reasons |= {r.reason for r in (await replay_case(case)).rejected}
    assert {
        "span_quoted",
        "span_not_found",
        "not_first_person",
        "not_current",
        "low_confidence",
    } <= reasons, reasons


@pytest.mark.parametrize("case", CASES, ids=[c.id for c in CASES])
async def test_recorded_output_meets_reviewed_expectation(case: EvalCase):
    result = await replay_case(case)
    assert result.ok, result.source.error_code
    failures = check_case(case, result)
    assert failures == [], failures
