"""Extractor output stored through PatternObservationRepo (handoff §4, §16 step 3)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.app.repositories.pattern_observation_repo import PatternObservationRepo
from src.app.services.patterns.extractor import (
    ExtractionSource,
    ExtractorSettings,
    PatternExtractor,
)
from tests._fakes.fake_dynamodb import FakeAioSession, FakeTable

TABLE = "mc_pattern_observations-test"
AT = datetime(2026, 9, 28, 12, 0, tzinfo=timezone.utc)
TEXT = (
    "Every request feels like one more thing piled on top. I’m overwhelmed, "
    "and I’m struggling to work out what to do first today."
)
RESPONSE = json.dumps(
    {
        "observations": [
            {
                "loop_family": "overwhelm",
                "raw_level": 3,
                "confidence": 0.93,
                "evidence_quote": TEXT,
                "pattern_tags": ["overload"],
                "rationale": "Multiple demands",
                "time_frame": "current",
                "voice": "first_person",
            }
        ]
    }
)


@pytest.fixture
def repo(monkeypatch: pytest.MonkeyPatch) -> PatternObservationRepo:
    monkeypatch.setenv("DYNAMODB_PATTERN_OBSERVATIONS_TABLE", TABLE)
    table = FakeTable(primary_key=["user_id", "sk"])
    return PatternObservationRepo(session=FakeAioSession({TABLE: table}))


def _extractor(*responses: object) -> PatternExtractor:
    svc = MagicMock()
    svc.send_with_overrides_async = AsyncMock(side_effect=list(responses))

    async def no_sleep(_s: float) -> None:
        return None

    return PatternExtractor(
        svc,
        settings=ExtractorSettings(max_attempts=1),
        clock=lambda: AT + timedelta(seconds=3),
        sleep=no_sleep,
    )


def _source() -> ExtractionSource:
    return ExtractionSource(
        user_id="u1",
        source_id="msg_1",
        source_version=1,
        source_type="chat",
        observed_at=AT,
        text=TEXT,
    )


async def test_accepted_observation_is_stored_and_replay_adds_nothing(repo):
    for _ in range(2):
        result = await _extractor(RESPONSE).extract(_source())
        assert await repo.save_source_result(result.source, result.observations)

    stored = await repo.list_active_since("u1", AT - timedelta(days=14))
    assert [(o.loop_family, o.raw_level) for o in stored] == [("overwhelm", 3)]
    assert TEXT[stored[0].evidence_start : stored[0].evidence_end] == TEXT
    source = await repo.get_source("u1", AT, "msg_1", 1)
    assert source is not None and source.status == "complete"


async def test_failure_is_an_error_marker_with_no_observation(repo):
    result = await _extractor(RuntimeError("down")).extract(_source())
    assert await repo.save_source_result(result.source, result.observations)

    assert await repo.list_active_since("u1", AT - timedelta(days=14)) == []
    source = await repo.get_source("u1", AT, "msg_1", 1)
    assert source is not None
    assert (source.status, source.error_code) == ("error", "model_error")
