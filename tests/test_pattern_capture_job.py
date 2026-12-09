"""SQS consumer Lambda: partial-batch responses (ReportBatchItemFailures).

Only records that did not complete are returned, so SQS redelivers just
those; after maxReceiveCount they land in the DLQ (alarmed).
"""

from __future__ import annotations

import asyncio
from typing import List

import pytest

from src.app.jobs import pattern_capture_job as job
from src.app.services.patterns.capture.message import CaptureMessage
from src.app.services.patterns.capture.processor import (
    CaptureOutcome,
    CaptureRetryableError,
)

TS = "2026-09-28T12:00:00.000000Z"


def _record(message_id: str, mid: str = "m1") -> dict:
    body = CaptureMessage.for_chat_turn(
        user_id="u1", conversation_id="c1", message_id=mid, message_ts=TS
    ).to_body()
    return {"messageId": message_id, "body": body}


class FakeProcessor:
    def __init__(self, behaviour=None):
        self.seen: List[str] = []
        self.behaviour = behaviour or {}
        self.in_flight = 0
        self.max_in_flight = 0

    async def process(self, msg: CaptureMessage) -> CaptureOutcome:
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        await asyncio.sleep(0.01)
        self.in_flight -= 1
        self.seen.append(msg.source_id)
        action = self.behaviour.get(msg.source_id)
        if action == "retry":
            raise CaptureRetryableError("model down")
        if action == "crash":
            raise RuntimeError("unexpected")
        return CaptureOutcome("stored", 1)


@pytest.fixture
def processor(monkeypatch):
    fake = FakeProcessor()
    monkeypatch.setattr(job, "get_processor", lambda: fake)
    return fake


def test_all_success_reports_no_failures(processor):
    result = job.lambda_handler({"Records": [_record("a"), _record("b", "m2")]}, None)
    assert result == {"batchItemFailures": []}
    assert sorted(processor.seen) == ["m1", "m2"]


def test_only_failed_records_are_reported(processor):
    processor.behaviour = {"m2": "retry", "m3": "crash"}
    records = [_record("a"), _record("b", "m2"), _record("c", "m3")]
    result = job.lambda_handler({"Records": records}, None)
    assert result == {
        "batchItemFailures": [{"itemIdentifier": "b"}, {"itemIdentifier": "c"}]
    }


def test_poison_message_is_acknowledged_without_processing(processor, caplog):
    """A malformed body can never succeed; don't cycle it into the DLQ."""
    with caplog.at_level("ERROR"):
        result = job.lambda_handler(
            {"Records": [{"messageId": "x", "body": "{not json"}]}, None
        )
    assert result == {"batchItemFailures": []}
    assert processor.seen == []
    assert "poison message dropped x" in caplog.text


def test_real_processor_is_gated_by_the_capture_switch(monkeypatch):
    from src.app.services.patterns.capture.mode import CaptureGate

    job.get_processor.cache_clear()
    monkeypatch.setattr(job, "get_openai_service", lambda: object())
    try:
        assert isinstance(job.get_processor()._gate, CaptureGate)
    finally:
        job.get_processor.cache_clear()


def test_unreadable_switch_redelivers_instead_of_acknowledging(monkeypatch):
    """Issue 3: an SSM outage must return the record to SQS, not drop it."""
    from unittest.mock import AsyncMock, MagicMock

    from src.app.services.patterns.capture.mode import CaptureGate, CaptureModeReader
    from src.app.services.patterns.capture.processor import CaptureProcessor

    async def failing_fetch(_name):
        raise RuntimeError("ssm down")

    gate = CaptureGate(
        CaptureModeReader(fetch=failing_fetch, stage="production-v2"),
        is_tester=lambda _u: True,
    )
    reader = MagicMock()
    reader.load = AsyncMock()
    real = CaptureProcessor(
        reader=reader, repo=MagicMock(), extractor=MagicMock(), gate=gate
    )
    monkeypatch.setattr(job, "get_processor", lambda: real)

    result = job.lambda_handler({"Records": [_record("a")]}, None)

    assert result == {"batchItemFailures": [{"itemIdentifier": "a"}]}
    reader.load.assert_not_awaited()


def test_empty_event_is_a_no_op(processor):
    assert job.lambda_handler({}, None) == {"batchItemFailures": []}


def test_records_run_concurrently_but_bounded(processor, monkeypatch):
    monkeypatch.setattr(job, "MAX_PARALLEL_RECORDS", 2)
    records = [_record(str(i), f"m{i}") for i in range(5)]
    assert job.lambda_handler({"Records": records}, None) == {"batchItemFailures": []}
    assert processor.max_in_flight == 2


def test_warm_invocations_reuse_one_event_loop(processor):
    job.lambda_handler({"Records": [_record("a")]}, None)
    job.lambda_handler({"Records": [_record("b", "m2")]}, None)
    assert processor.seen == ["m1", "m2"]


def test_unexpected_failure_logs_no_exception_message(processor, caplog):
    processor.behaviour = {"m1": "crash"}
    job.lambda_handler({"Records": [_record("a")]}, None)
    assert "RuntimeError" in caplog.text
    assert "unexpected" not in caplog.text  # the exception's message
