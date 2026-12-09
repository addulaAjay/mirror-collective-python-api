"""Validation of extractor output (handoff V1.1 §3–4).

These are hand-written adversarial model outputs: each one breaks exactly one
rule and must produce no observation. Recorded real model outputs live in the
eval set (tests/test_pattern_extraction_eval_set.py).
"""

from __future__ import annotations

import json

import pytest

from src.app.services.patterns.extraction_validation import (
    MalformedExtraction,
    locate_span,
    parse_payload,
    quoted_regions,
    validate_observations,
)

SOURCE = (
    "Every request feels like one more thing piled on top. I’m overwhelmed, "
    "and I’m struggling to work out what to do first today."
)
MOTIFS = frozenset({"feather", "spiral", "waves", "tear", "water_drop"})


def _obs(**overrides):
    base = {
        "loop_family": "overwhelm",
        "raw_level": 3,
        "confidence": 0.93,
        "evidence_quote": SOURCE,
        "pattern_tags": ["overload", "competing_demands"],
        "rationale": "Multiple demands and difficulty choosing a next step",
        "time_frame": "current",
        "voice": "first_person",
    }
    return {**base, **overrides}


def _validate(items, source=SOURCE, min_confidence=0.70):
    return validate_observations(
        items, source, min_confidence=min_confidence, excluded_tags=MOTIFS
    )


# ── payload parsing ────────────────────────────────────────────────────────


class TestParsePayload:
    def test_returns_observation_list(self):
        assert parse_payload(json.dumps({"observations": [_obs()]})) == [_obs()]

    def test_empty_list_is_valid(self):
        assert parse_payload('{"observations": []}') == []

    @pytest.mark.parametrize(
        "raw",
        ["", "   ", "not json", "[]", '{"observations": {}}', '{"other": []}', "null"],
    )
    def test_unusable_payload_raises(self, raw):
        with pytest.raises(MalformedExtraction):
            parse_payload(raw)

    def test_fenced_json_is_accepted(self):
        raw = "```json\n" + json.dumps({"observations": []}) + "\n```"
        assert parse_payload(raw) == []


# ── spans ──────────────────────────────────────────────────────────────────


class TestLocateSpan:
    def test_section6_span_covers_125_code_points(self):
        assert len(SOURCE) == 125
        assert locate_span(SOURCE, SOURCE) == (0, 125)

    def test_straight_apostrophe_matches_curly_source(self):
        span = locate_span(SOURCE, "I'm overwhelmed")
        assert span is not None
        assert SOURCE[span[0] : span[1]] == "I’m overwhelmed"

    def test_surrounding_whitespace_is_ignored(self):
        span = locate_span(SOURCE, "  I’m overwhelmed  ")
        assert span is not None
        assert SOURCE[span[0] : span[1]] == "I’m overwhelmed"

    @pytest.mark.parametrize("quote", ["", "   ", "I am overwhelmed", "ok"])
    def test_missing_or_trivial_quote_is_none(self, quote):
        assert locate_span(SOURCE, quote) is None


class TestQuotedRegions:
    def test_straight_and_curly_pairs(self):
        text = 'She said "you are too much" and “never again”.'
        regions = quoted_regions(text)
        assert [text[s:e] for s, e in regions] == [
            '"you are too much"',
            "“never again”",
        ]

    def test_unclosed_quote_has_no_region(self):
        assert quoted_regions('I said "wait') == ()

    def test_apostrophes_are_not_quotes(self):
        assert quoted_regions("I can't and I won't") == ()


# ── observation rules ──────────────────────────────────────────────────────


class TestAccepts:
    def test_section6_observation(self):
        out = _validate([_obs()])
        assert out.rejected == ()
        (c,) = out.accepted
        assert (c.loop_family, c.raw_level, c.confidence) == ("overwhelm", 3, 0.93)
        assert (c.evidence_start, c.evidence_end) == (0, 125)
        assert c.pattern_tags == ("overload", "competing_demands")

    def test_recent_time_frame_is_current_enough(self):
        assert len(_validate([_obs(time_frame="recent")]).accepted) == 1

    def test_confidence_exactly_at_gate(self):
        assert len(_validate([_obs(confidence=0.70)]).accepted) == 1

    def test_two_distinct_families(self):
        items = [
            _obs(),
            _obs(
                loop_family="agency",
                raw_level=1,
                evidence_quote="I’m struggling to work out what to do first",
                pattern_tags=[],
            ),
        ]
        assert [c.loop_family for c in _validate(items).accepted] == [
            "overwhelm",
            "agency",
        ]

    def test_empty_list_accepts_nothing(self):
        out = _validate([])
        assert out.accepted == () and out.rejected == ()


class TestRejects:
    @pytest.mark.parametrize(
        "overrides, reason",
        [
            ({"loop_family": "anxiety"}, "invalid"),
            ({"loop_family": "waves"}, "invalid"),
            ({"raw_level": 5}, "invalid"),
            ({"raw_level": -1}, "invalid"),
            ({"raw_level": 2.5}, "invalid"),
            ({"raw_level": True}, "invalid"),
            ({"confidence": 1.2}, "invalid"),
            ({"confidence": "high"}, "invalid"),
            ({"time_frame": "someday"}, "invalid"),
            ({"confidence": 0.69}, "low_confidence"),
            ({"evidence_quote": "I am drowning in work"}, "span_not_found"),
            ({"time_frame": "past"}, "not_current"),
            ({"time_frame": "hypothetical"}, "not_current"),
            ({"voice": "quoted_speech"}, "not_first_person"),
            ({"voice": "about_others"}, "not_first_person"),
        ],
    )
    def test_single_rule_violation(self, overrides, reason):
        out = _validate([_obs(**overrides)])
        assert out.accepted == ()
        assert [r.reason for r in out.rejected] == [reason]

    def test_missing_field_is_invalid(self):
        item = _obs()
        del item["evidence_quote"]
        assert [r.reason for r in _validate([item]).rejected] == ["invalid"]

    def test_non_dict_item_is_invalid(self):
        assert [r.reason for r in _validate(["overwhelm"]).rejected] == ["invalid"]

    def test_span_inside_quoted_speech(self):
        source = 'My boss said "I am so overwhelmed by this team" yesterday.'
        out = _validate(
            [_obs(evidence_quote="I am so overwhelmed by this team")], source=source
        )
        assert [r.reason for r in out.rejected] == ["span_quoted"]

    def test_span_covering_more_than_the_quote_is_allowed(self):
        source = 'I keep saying "sure, fine" when I want to say no.'
        out = _validate(
            [
                _obs(
                    loop_family="self_silencing",
                    raw_level=2,
                    evidence_quote=source,
                    pattern_tags=["not_speaking"],
                )
            ],
            source=source,
        )
        assert len(out.accepted) == 1

    def test_duplicate_family_keeps_highest_confidence(self):
        items = [
            _obs(confidence=0.80, raw_level=2),
            _obs(confidence=0.95, raw_level=3),
        ]
        out = _validate(items)
        assert [(c.raw_level, c.confidence) for c in out.accepted] == [(3, 0.95)]
        assert [(r.index, r.reason) for r in out.rejected] == [(0, "duplicate_family")]

    def test_rejections_carry_no_text(self):
        out = _validate([_obs(evidence_quote="I am drowning in work")])
        (r,) = out.rejected
        assert set(vars(r)) == {"index", "loop_family", "reason"}


class TestTags:
    def test_motif_ids_are_never_tags(self):
        out = _validate([_obs(pattern_tags=["overload", "waves", "tear"])])
        assert out.accepted[0].pattern_tags == ("overload",)

    def test_tags_are_normalised_deduped_and_capped(self):
        tags = ["Overload", "competing demands", "overload", "a", "b_c", "d_e", "f_g"]
        out = _validate([_obs(pattern_tags=tags)])
        assert out.accepted[0].pattern_tags == (
            "overload",
            "competing_demands",
            "b_c",
            "d_e",
            "f_g",
        )

    def test_agency_zero_always_tagged_agency_low(self):
        out = _validate(
            [
                _obs(
                    loop_family="agency",
                    raw_level=0,
                    evidence_quote="I’m struggling to work out what to do first",
                    pattern_tags=[],
                )
            ]
        )
        assert out.accepted[0].pattern_tags == ("agency_low",)

    def test_agency_low_dropped_from_capable_agency(self):
        out = _validate(
            [
                _obs(
                    loop_family="agency",
                    raw_level=3,
                    evidence_quote="I’m struggling to work out what to do first",
                    pattern_tags=["agency_low", "first_step"],
                )
            ]
        )
        assert out.accepted[0].pattern_tags == ("first_step",)

    def test_agency_low_dropped_from_other_families(self):
        out = _validate([_obs(pattern_tags=["overload", "agency_low"])])
        assert out.accepted[0].pattern_tags == ("overload",)

    def test_rationale_is_trimmed_to_storage_limit(self):
        out = _validate([_obs(rationale="x" * 900)])
        assert len(out.accepted[0].rationale) == 500
