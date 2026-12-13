"""Capture consumer: saved chat turn -> extractor -> observation store.

Handoff §4 / §13: extraction reads the SAVED source (never queue text), counts
only evidence in the new source, replay adds nothing, an extraction failure is
a processing error (not a zero observation), and a deleted source or erased
account can't be resurrected by a late result.
"""

from __future__ import annotations

import json
import logging
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.app.repositories.pattern_observation_repo import PatternObservationRepo
from src.app.services.patterns.capture.message import CaptureMessage
from src.app.services.patterns.capture.mode import CaptureGate, CaptureMode
from src.app.services.patterns.capture.processor import (
    CaptureProcessor,
    CaptureRetryableError,
)
from src.app.services.patterns.capture.source_reader import ChatSourceReader
from src.app.services.patterns.extractor import ExtractorSettings, PatternExtractor
from tests._fakes.fake_dynamodb import FakeAioSession, FakeTable

pytestmark = pytest.mark.asyncio

OBS_TABLE = "obs-test"
MSG_TABLE = "messages-test"
CONV_TABLE = "conversations-test"

TEXT = (
    "Every request feels like one more thing piled on top. I’m overwhelmed, "
    "and I’m struggling to work out what to do first today."
)
TS = "2026-09-28T12:00:00.123456Z"
EARLIER = "2026-09-28T11:59:00.000000Z"

OVERWHELM = {
    "loop_family": "overwhelm",
    "raw_level": 3,
    "confidence": 0.93,
    "evidence_quote": TEXT,
    "pattern_tags": ["overload"],
    "rationale": "Multiple demands",
    "time_frame": "current",
    "voice": "first_person",
}


@pytest.fixture
def tables(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DYNAMODB_PATTERN_OBSERVATIONS_TABLE", OBS_TABLE)
    monkeypatch.setenv("DYNAMODB_MESSAGES_TABLE", MSG_TABLE)
    monkeypatch.setenv("DYNAMODB_CONVERSATIONS_TABLE", CONV_TABLE)
    t = {
        OBS_TABLE: FakeTable(primary_key=["user_id", "sk"]),
        MSG_TABLE: FakeTable(primary_key=["conversation_id", "timestamp"]),
        CONV_TABLE: FakeTable(primary_key=["conversation_id", "user_id"]),
    }
    return t


@pytest.fixture
def session(tables):
    return FakeAioSession(tables)


@pytest.fixture
def repo(session) -> PatternObservationRepo:
    return PatternObservationRepo(session=session)


def _openai(*payloads: Any) -> MagicMock:
    svc = MagicMock()
    svc.send_with_overrides_async = AsyncMock(side_effect=list(payloads))
    return svc


def _payload(*observations: dict) -> str:
    return json.dumps({"observations": list(observations)})


async def _no_sleep(_s: float) -> None:
    return None


def _processor(session, repo, openai, gate=None) -> CaptureProcessor:
    extractor = PatternExtractor(
        openai,
        settings=ExtractorSettings(max_attempts=1),
        sleep=_no_sleep,
        excluded_tags=frozenset(),
    )
    return CaptureProcessor(
        reader=ChatSourceReader(session=session),
        repo=repo,
        extractor=extractor,
        gate=gate,
    )


async def _seed(tables, *, role="user", owner="u1", ts=TS, mid="m1", text=TEXT):
    await tables[CONV_TABLE].put_item(
        Item={"conversation_id": "c1", "user_id": owner, "title": "t"}
    )
    await tables[MSG_TABLE].put_item(
        Item={
            "conversation_id": "c1",
            "timestamp": ts,
            "message_id": mid,
            "role": role,
            "content": text,
        }
    )


def _msg(user="u1", mid="m1", ts=TS, version=1) -> CaptureMessage:
    return CaptureMessage.for_chat_turn(
        user_id=user,
        conversation_id="c1",
        message_id=mid,
        message_ts=ts,
        source_version=version,
    )


async def _active(repo, user="u1"):
    msg = _msg()
    return await repo.list_active_since(user, msg.observed_at - timedelta(days=1))


async def test_saved_turn_becomes_an_observation_with_context(tables, session, repo):
    await _seed(tables, ts=EARLIER, mid="m0", text="I had a long week.")
    await _seed(tables)
    openai = _openai(_payload(OVERWHELM))

    outcome = await _processor(session, repo, openai).process(_msg())

    assert outcome.status == "stored"
    assert outcome.observations == 1
    rows = await _active(repo)
    assert [(r.source_id, r.loop_family, r.raw_level) for r in rows] == [
        ("m1", "overwhelm", 3)
    ]
    assert rows[0].observed_at == _msg().observed_at
    # The extractor saw the saved text and the earlier turn as context only.
    sent = openai.send_with_overrides_async.call_args.kwargs["messages"][1].content
    assert TEXT in sent and "I had a long week." in sent


async def test_replay_reuses_the_accepted_result(tables, session, repo):
    await _seed(tables)
    openai = _openai(_payload(OVERWHELM))
    processor = _processor(session, repo, openai)

    await processor.process(_msg())
    outcome = await processor.process(_msg())

    assert outcome.status == "replayed"
    assert openai.send_with_overrides_async.await_count == 1
    assert len(await _active(repo)) == 1


async def test_deleted_message_removes_evidence_and_blocks_late_result(
    tables, session, repo
):
    await _seed(tables)
    processor = _processor(session, repo, _openai(_payload(OVERWHELM)))
    await processor.process(_msg())

    await tables[MSG_TABLE].delete_item(Key={"conversation_id": "c1", "timestamp": TS})
    outcome = await processor.process(_msg())

    assert outcome.status == "deleted"
    assert await _active(repo) == []
    # A slower duplicate of the original result cannot bring it back.
    msg = _msg()
    assert (
        await repo.get_source("u1", msg.observed_at, "m1", 1) is None
    ), "source marker removed with the evidence"


async def test_message_in_someone_elses_conversation_is_not_read(tables, session, repo):
    await _seed(tables, owner="someone-else")
    openai = _openai(_payload(OVERWHELM))

    outcome = await _processor(session, repo, openai).process(_msg())

    assert outcome.status == "deleted"
    openai.send_with_overrides_async.assert_not_awaited()
    assert await _active(repo) == []


async def test_message_id_mismatch_is_treated_as_missing(tables, session, repo):
    await _seed(tables, mid="other")
    openai = _openai(_payload(OVERWHELM))
    outcome = await _processor(session, repo, openai).process(_msg())
    assert outcome.status == "deleted"
    openai.send_with_overrides_async.assert_not_awaited()


async def test_assistant_turns_are_never_evidence(tables, session, repo):
    await _seed(tables, role="assistant")
    openai = _openai(_payload(OVERWHELM))
    outcome = await _processor(session, repo, openai).process(_msg())
    assert outcome.status == "skipped"
    openai.send_with_overrides_async.assert_not_awaited()


async def test_stale_event_for_an_edited_message_is_skipped(tables, session, repo):
    await _seed(tables)
    await tables[MSG_TABLE].update_item(
        Key={"conversation_id": "c1", "timestamp": TS},
        UpdateExpression="SET version = :v",
        ExpressionAttributeValues={":v": 2},
    )
    openai = _openai(_payload(OVERWHELM))
    outcome = await _processor(session, repo, openai).process(_msg(version=1))
    assert outcome.status == "skipped"
    openai.send_with_overrides_async.assert_not_awaited()


async def test_extraction_failure_is_recorded_and_retried(tables, session, repo):
    await _seed(tables)
    processor = _processor(session, repo, _openai(RuntimeError("down")))

    with pytest.raises(CaptureRetryableError):
        await processor.process(_msg())

    msg = _msg()
    marker = await repo.get_source("u1", msg.observed_at, "m1", 1)
    assert marker is not None and marker.status == "error"
    assert await _active(repo) == []  # never a zero-strength observation

    retry = _processor(session, repo, _openai(_payload(OVERWHELM)))
    assert (await retry.process(msg)).status == "stored"
    assert len(await _active(repo)) == 1


async def test_erased_user_gets_no_new_evidence(tables, session, repo):
    await _seed(tables)
    await repo.erase_user("u1")
    outcome = await _processor(session, repo, _openai(_payload(OVERWHELM))).process(
        _msg()
    )
    assert outcome.status == "ignored"
    assert await _active(repo) == []


async def test_failure_for_a_source_deleted_mid_flight_is_not_retried(
    tables, session, repo
):
    await _seed(tables)
    msg = _msg()

    class DeletingOpenAI:
        async def send_with_overrides_async(self, **_kw):
            await repo.delete_source("u1", msg.observed_at, "m1")
            raise RuntimeError("down")

    outcome = await _processor(session, repo, DeletingOpenAI()).process(msg)
    assert outcome.status == "ignored"
    assert await _active(repo) == []


class _FixedMode:
    def __init__(self, mode: CaptureMode):
        self._mode = mode

    async def mode(self) -> CaptureMode:
        return self._mode


@pytest.mark.parametrize(
    "mode,is_tester",
    [("off", True), ("testers", False)],
    ids=["kill-switch-off", "user-left-tester-list"],
)
async def test_queued_turn_is_dropped_when_capture_is_not_allowed(
    tables, session, repo, mode, is_tester
):
    await _seed(tables)
    openai = _openai(_payload(OVERWHELM))
    gate = CaptureGate(_FixedMode(mode), is_tester=lambda _u: is_tester)

    outcome = await _processor(session, repo, openai, gate).process(_msg())

    assert outcome.status == "skipped"
    openai.send_with_overrides_async.assert_not_awaited()
    assert await _active(repo) == []
    assert tables[MSG_TABLE].read_calls == [], "saved text is not even read"


async def test_unreadable_switch_raises_retryable_instead_of_skipping(
    tables, session, repo
):
    """An SSM failure must not acknowledge the record as skipped: SQS redelivers
    it once the switch is readable again."""
    await _seed(tables)
    openai = _openai(_payload(OVERWHELM))
    gate = CaptureGate(_FixedMode("unknown"), is_tester=lambda _u: True)

    with pytest.raises(CaptureRetryableError):
        await _processor(session, repo, openai, gate).process(_msg())

    openai.send_with_overrides_async.assert_not_awaited()
    assert tables[MSG_TABLE].read_calls == []


@pytest.mark.parametrize("mode,is_tester", [("all", False), ("testers", True)])
async def test_queued_turn_is_processed_when_capture_is_allowed(
    tables, session, repo, mode, is_tester
):
    await _seed(tables)
    gate = CaptureGate(_FixedMode(mode), is_tester=lambda _u: is_tester)
    processor = _processor(session, repo, _openai(_payload(OVERWHELM)), gate)
    assert (await processor.process(_msg())).status == "stored"


async def test_saved_turn_is_read_strongly_consistent(tables, session, repo):
    await _seed(tables)
    await _processor(session, repo, _openai(_payload(OVERWHELM))).process(_msg())
    reads = tables[CONV_TABLE].read_calls + tables[MSG_TABLE].read_calls
    assert reads and all(kw.get("ConsistentRead") is True for _n, kw in reads)


# ── pending markers (final review issue 5) ──────────────────────────────


async def _mark(repo, msg: CaptureMessage, retry_count: int = 0):
    from src.app.services.patterns.capture.enqueue import pending_marker

    rec = pending_marker(msg, msg.observed_at + timedelta(seconds=1))
    await repo.mark_pending(rec.model_copy(update={"retry_count": retry_count}))


async def test_processed_marker_replaces_pending_and_keeps_retry_ids(
    tables, session, repo
):
    await _seed(tables)
    msg = _msg()
    await _mark(repo, msg, retry_count=2)

    await _processor(session, repo, _openai(_payload(OVERWHELM))).process(msg)

    marker = await repo.get_source("u1", msg.observed_at, "m1", 1)
    assert marker is not None and marker.status == "complete"
    assert (marker.conversation_id, marker.message_ts, marker.retry_count) == (
        "c1",
        TS,
        2,
    )


async def test_error_marker_keeps_the_ids_retry_needs(tables, session, repo):
    await _seed(tables)
    msg = _msg()
    await _mark(repo, msg)
    with pytest.raises(CaptureRetryableError):
        await _processor(session, repo, _openai(RuntimeError("down"))).process(msg)
    marker = await repo.get_source("u1", msg.observed_at, "m1", 1)
    assert marker is not None and marker.status == "error"
    assert (marker.conversation_id, marker.message_ts) == ("c1", TS)


async def test_turn_dropped_by_the_switch_clears_its_pending_marker(
    tables, session, repo
):
    """Otherwise it would time out and show 'analysis failed' for a turn that
    was deliberately not analysed."""
    await _seed(tables)
    msg = _msg()
    await _mark(repo, msg)
    gate = CaptureGate(_FixedMode("off"), is_tester=lambda _u: True)
    await _processor(session, repo, _openai(), gate).process(msg)
    assert await repo.get_source("u1", msg.observed_at, "m1", 1) is None


async def test_assistant_turn_clears_its_pending_marker(tables, session, repo):
    await _seed(tables, role="assistant")
    msg = _msg()
    await _mark(repo, msg)
    outcome = await _processor(session, repo, _openai()).process(msg)
    assert outcome.status == "skipped"
    assert await repo.get_source("u1", msg.observed_at, "m1", 1) is None


async def test_unreadable_switch_keeps_the_pending_marker(tables, session, repo):
    await _seed(tables)
    msg = _msg()
    await _mark(repo, msg)
    gate = CaptureGate(_FixedMode("unknown"), is_tester=lambda _u: True)
    with pytest.raises(CaptureRetryableError):
        await _processor(session, repo, _openai(), gate).process(msg)
    marker = await repo.get_source("u1", msg.observed_at, "m1", 1)
    assert marker is not None and marker.status == "pending"


class _Collect(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.NOTSET)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


async def test_outcome_line_reaches_lambda_logs_when_root_is_warning(
    tables, session, repo
):
    """The Lambda runtime leaves the root logger at WARNING. The per-record
    outcome line is what CAPTURE_PIPELINE.md tells operators to look for
    (``pattern capture processed: … status=stored``), so it must not be
    filtered out by the root level."""
    await _seed(tables)
    root = logging.getLogger()
    handler = _Collect()
    old_level = root.level
    root.setLevel(logging.WARNING)
    root.addHandler(handler)
    try:
        await _processor(session, repo, _openai(_payload(OVERWHELM))).process(_msg())
    finally:
        root.removeHandler(handler)
        root.setLevel(old_level)

    assert "pattern capture processed: source=m1 v1 status=stored observations=1" in (
        handler.lines
    )
    # Ids and counts only: the chat text is never logged.
    assert not any(TEXT in line for line in handler.lines)
