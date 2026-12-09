"""PatternExtractor: model call, retries, failure handling and record mapping."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Any, List
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.app.models.pattern_observation import ObservationRecord, SourceRecord
from src.app.services.patterns.extraction_prompt import SYSTEM_PROMPT
from src.app.services.patterns.extraction_schema import response_format
from src.app.services.patterns.extractor import (
    EXTRACTOR_VERSION,
    ContextTurn,
    ExtractionSource,
    ExtractorSettings,
    PatternExtractor,
)

SOURCE_TEXT = (
    "Every request feels like one more thing piled on top. I’m overwhelmed, "
    "and I’m struggling to work out what to do first today."
)
OBSERVED_AT = datetime(2026, 9, 28, 12, 0, tzinfo=timezone.utc)
PROCESSED_AT = datetime(2026, 9, 28, 12, 0, 5, tzinfo=timezone.utc)


def _source(**overrides: Any) -> ExtractionSource:
    base = {
        "user_id": "user-1",
        "source_id": "reflection_20260928_01",
        "source_version": 1,
        "source_type": "reflection",
        "observed_at": OBSERVED_AT,
        "text": SOURCE_TEXT,
    }
    return ExtractionSource(**{**base, **overrides})


def _payload(*observations: dict) -> str:
    return json.dumps({"observations": list(observations)})


SECTION6 = {
    "loop_family": "overwhelm",
    "raw_level": 3,
    "confidence": 0.93,
    "evidence_quote": SOURCE_TEXT,
    "pattern_tags": ["overload", "competing_demands"],
    "rationale": "Multiple demands and current difficulty choosing a next step",
    "time_frame": "current",
    "voice": "first_person",
}


def _service(*responses: Any) -> MagicMock:
    svc = MagicMock()
    svc.send_with_overrides_async = AsyncMock(side_effect=list(responses))
    return svc


async def _no_sleep(_seconds: float) -> None:
    return None


def _extractor(svc: MagicMock, **settings: Any) -> PatternExtractor:
    return PatternExtractor(
        svc,
        settings=ExtractorSettings(**settings),
        clock=lambda: PROCESSED_AT,
        sleep=_no_sleep,
        excluded_tags=frozenset({"waves"}),
    )


class TestSuccess:
    async def test_section6_maps_onto_observation_record(self):
        result = await _extractor(_service(_payload(SECTION6))).extract(_source())

        assert result.ok
        (obs,) = result.observations
        assert isinstance(obs, ObservationRecord)
        assert obs.model_dump() == {
            "user_id": "user-1",
            "source_id": "reflection_20260928_01",
            "source_version": 1,
            "source_type": "reflection",
            "observed_at": OBSERVED_AT,
            "loop_family": "overwhelm",
            "raw_level": 3,
            "confidence": 0.93,
            "evidence_start": 0,
            "evidence_end": 125,
            "pattern_tags": ["overload", "competing_demands"],
            "rationale": "Multiple demands and current difficulty choosing a next step",
            "extractor_version": EXTRACTOR_VERSION,
            "config_version": "rr-1.1",
        }
        assert result.source == SourceRecord(
            user_id="user-1",
            source_id="reflection_20260928_01",
            source_version=1,
            source_type="reflection",
            observed_at=OBSERVED_AT,
            status="complete",
            observation_count=1,
            extractor_version=EXTRACTOR_VERSION,
            processed_at=PROCESSED_AT,
        )
        assert result.attempts == 1

    async def test_empty_list_is_a_complete_source_with_no_observations(self):
        result = await _extractor(_service(_payload())).extract(_source())
        assert result.ok
        assert result.observations == ()
        assert result.source.observation_count == 0

    async def test_rejected_observations_are_reported_not_stored(self):
        low = {**SECTION6, "confidence": 0.5}
        result = await _extractor(_service(_payload(low))).extract(_source())
        assert result.ok and result.observations == ()
        assert [r.reason for r in result.rejected] == ["low_confidence"]

    async def test_blank_source_skips_the_model(self):
        svc = _service()
        result = await _extractor(svc).extract(_source(text="   \n "))
        assert result.ok and result.observations == ()
        assert result.attempts == 0
        svc.send_with_overrides_async.assert_not_awaited()


class TestRequest:
    async def test_uses_gpt_4o_mini_strict_schema_temperature_zero(self):
        svc = _service(_payload())
        await _extractor(svc).extract(_source())

        kwargs = svc.send_with_overrides_async.await_args.kwargs
        assert kwargs["model"] == "gpt-4o-mini"
        assert kwargs["temperature"] == 0.0
        assert kwargs["response_format"] == response_format()
        assert kwargs["response_format"]["type"] == "json_schema"
        assert kwargs["response_format"]["json_schema"]["strict"] is True

    async def test_messages_separate_context_from_source(self):
        svc = _service(_payload())
        context = (
            ContextTurn(role="assistant", text="You could take a break."),
            ContextTurn(role="user", text="Earlier message."),
        )
        await _extractor(svc).extract(_source(context=context))

        system, user = svc.send_with_overrides_async.await_args.kwargs["messages"]
        assert (system.role, system.content) == ("system", SYSTEM_PROMPT)
        assert user.role == "user"
        ctx_part, src_part = user.content.split("SOURCE", 1)
        assert "[assistant] You could take a break." in ctx_part
        assert "[user] Earlier message." in ctx_part
        assert SOURCE_TEXT in src_part
        assert SOURCE_TEXT not in ctx_part

    async def test_context_is_bounded(self):
        svc = _service(_payload())
        context = tuple(ContextTurn(role="user", text=f"turn {i}") for i in range(10))
        await _extractor(svc, max_context_turns=3).extract(_source(context=context))
        content = svc.send_with_overrides_async.await_args.kwargs["messages"][1].content
        assert "turn 6" not in content
        assert all(f"turn {i}" in content for i in (7, 8, 9))

    async def test_long_source_is_truncated_and_spans_stay_valid(self):
        svc = _service(_payload(SECTION6))
        text = SOURCE_TEXT + " " + "x" * 500
        result = await _extractor(svc, max_source_chars=200).extract(_source(text=text))
        content = svc.send_with_overrides_async.await_args.kwargs["messages"][1].content
        assert "x" * 100 not in content
        (obs,) = result.observations
        assert text[obs.evidence_start : obs.evidence_end] == SOURCE_TEXT

    def test_system_prompt_states_the_rules(self):
        lowered = SYSTEM_PROMPT.lower()
        for phrase in (
            "json",
            "motif",
            "quoted",
            "hypothetical",
            "negation",
            "no longer",
            "empty list",
            "0.70",
        ):
            assert phrase in lowered, phrase
        for family in (
            "pressure",
            "overwhelm",
            "grief",
            "self_silencing",
            "agency",
            "transition",
        ):
            assert family in SYSTEM_PROMPT


class TestFailures:
    async def test_retry_after_malformed_output_then_success(self):
        svc = _service("not json", _payload(SECTION6))
        result = await _extractor(svc).extract(_source())
        assert result.ok and len(result.observations) == 1
        assert result.attempts == 2

    async def test_retry_after_model_error_then_success(self):
        svc = _service(RuntimeError("boom"), _payload(SECTION6))
        result = await _extractor(svc).extract(_source())
        assert result.ok and result.attempts == 2

    @pytest.mark.parametrize(
        "responses, code",
        [
            (["nope", "{}"], "malformed_output"),
            ([RuntimeError("a"), RuntimeError("b")], "model_error"),
        ],
    )
    async def test_exhausted_retries_store_an_error_and_no_observation(
        self, responses: List[Any], code: str
    ):
        svc = _service(*responses)
        result = await _extractor(svc, max_attempts=2).extract(_source())
        assert not result.ok
        assert result.observations == ()
        assert result.source.status == "error"
        assert result.source.error_code == code
        assert result.source.observation_count == 0
        assert svc.send_with_overrides_async.await_count == 2

    async def test_timeout_is_an_error_not_a_zero(self):
        async def hang(**_kwargs: Any) -> str:
            await asyncio.sleep(5)
            return _payload(SECTION6)

        svc = MagicMock()
        svc.send_with_overrides_async = hang
        result = await _extractor(svc, timeout_seconds=0.01, max_attempts=1).extract(
            _source()
        )
        assert result.source.status == "error"
        assert result.source.error_code == "timeout"
        assert result.observations == ()

    async def test_logs_ids_never_text(self, caplog: pytest.LogCaptureFixture):
        caplog.set_level(logging.DEBUG)
        svc = _service(RuntimeError(SOURCE_TEXT), "nope")
        await _extractor(svc).extract(_source())
        joined = " ".join(r.getMessage() for r in caplog.records)
        assert "reflection_20260928_01" in joined
        assert "overwhelmed" not in joined


class TestSource:
    def test_naive_timestamp_rejected(self):
        with pytest.raises(ValueError):
            _source(observed_at=datetime(2026, 9, 28, 12, 0))

    def test_only_user_and_assistant_context_roles(self):
        with pytest.raises(ValueError):
            ContextTurn(role="system", text="x")  # type: ignore[arg-type]

    def test_settings_are_frozen(self):
        settings = ExtractorSettings()
        with pytest.raises(Exception):
            settings.model = "gpt-4o"  # type: ignore[misc]
