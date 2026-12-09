"""Capture stage 1: enqueue after a chat turn is saved (handoff §2, §4).

The enqueue is best-effort: it must never fail or noticeably slow the chat
reply, it carries identifiers only (no user text), and it is OFF unless the
per-stage capture-mode parameter turns it on.
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import List, Optional

import pytest

from src.app.services.patterns.capture.enqueue import CaptureEnqueuer
from src.app.services.patterns.capture.message import (
    CaptureMessage,
    InvalidCaptureMessage,
)
from src.app.services.patterns.capture.mode import (
    CACHE_TTL_SECONDS,
    UNKNOWN_TTL_SECONDS,
    CaptureGate,
    CaptureModeReader,
    parameter_name,
)

pytestmark = pytest.mark.asyncio

TS = "2026-09-28T12:00:00.123456Z"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class FakeFetch:
    def __init__(self, value: Optional[str] = "all", error: Optional[Exception] = None):
        self.value = value
        self.error = error
        self.calls: List[str] = []

    async def __call__(self, name: str) -> Optional[str]:
        self.calls.append(name)
        if self.error:
            raise self.error
        return self.value


class FakeSend:
    def __init__(self, error: Optional[Exception] = None, delay: float = 0.0):
        self.bodies: List[str] = []
        self.error = error
        self.delay = delay

    async def __call__(self, body: str) -> None:
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        self.bodies.append(body)


def _reader(value="all", error=None, stage="production-v2", clock=None):
    fetch = FakeFetch(value, error)
    reader = CaptureModeReader(fetch=fetch, stage=stage, clock=clock or Clock())
    return reader, fetch


def _enqueuer(mode="all", send=None, testers=frozenset({"tester"}), **kw):
    reader, _ = _reader(mode)
    return CaptureEnqueuer(
        mode_reader=reader,
        send=send or FakeSend(),
        is_tester=lambda uid: uid in testers,
        **kw,
    )


async def _enqueue(enq, user="u1"):
    return await enq.enqueue_chat_turn(
        user_id=user, conversation_id="c1", message_id="m1", message_ts=TS
    )


# ── message ──────────────────────────────────────────────────────────────


def test_message_round_trip_carries_ids_only():
    msg = CaptureMessage.for_chat_turn(
        user_id="u1", conversation_id="c1", message_id="m1", message_ts=TS
    )
    body = msg.to_body()
    assert set(json.loads(body)) == {
        "schema",
        "event",
        "user_id",
        "source_type",
        "source_id",
        "source_version",
        "conversation_id",
        "message_ts",
        "enqueued_at",
    }
    back = CaptureMessage.from_body(body)
    assert back == msg
    assert back.source_version == 1
    assert back.observed_at.isoformat() == "2026-09-28T12:00:00.123456+00:00"


@pytest.mark.parametrize(
    "body",
    [
        "not json",
        "[]",
        json.dumps({"schema": 1}),
        json.dumps(
            {
                "schema": 99,
                "event": "source_saved",
                "user_id": "u1",
                "source_type": "chat",
                "source_id": "m1",
                "source_version": 1,
                "conversation_id": "c1",
                "message_ts": TS,
                "enqueued_at": TS,
            }
        ),
        json.dumps(
            {
                "schema": 1,
                "event": "source_saved",
                "user_id": "u1",
                "source_type": "chat",
                "source_id": "m#1",
                "source_version": 1,
                "conversation_id": "c1",
                "message_ts": TS,
                "enqueued_at": TS,
            }
        ),
        json.dumps(
            {
                "schema": 1,
                "event": "source_saved",
                "user_id": "u1",
                "source_type": "chat",
                "source_id": "m1",
                "source_version": 1,
                "conversation_id": "c1",
                "message_ts": "yesterday",
                "enqueued_at": TS,
            }
        ),
    ],
)
def test_message_rejects_malformed_bodies(body):
    with pytest.raises(InvalidCaptureMessage):
        CaptureMessage.from_body(body)


# ── mode ─────────────────────────────────────────────────────────────────


def test_parameter_name_is_per_stage():
    assert parameter_name("production-v2") == (
        "/mirror-collective/production-v2/reflection-room/capture-mode"
    )


@pytest.mark.parametrize(
    "value,expected",
    [
        ("off", "off"),
        ("testers", "testers"),
        ("all", "all"),
        (" ALL \n", "all"),
        ("true", "off"),
        ("", "off"),
        (None, "off"),
    ],
)
async def test_mode_parses_and_fails_closed(value, expected):
    reader, _ = _reader(value)
    assert await reader.mode() == expected


async def test_mode_is_unknown_when_the_parameter_cannot_be_read():
    """A read failure is not an answer: it must not look like 'off'
    (the consumer would acknowledge real work as skipped)."""
    reader, _ = _reader(error=RuntimeError("AccessDenied"))
    assert await reader.mode() == "unknown"


async def test_missing_parameter_is_a_definite_off():
    reader, _ = _reader(value=None)
    assert await reader.mode() == "off"


async def test_mode_is_off_without_a_stage_and_does_not_call_ssm():
    reader, fetch = _reader("all", stage="")
    assert await reader.mode() == "off"
    assert fetch.calls == []


async def test_mode_is_cached_for_the_ttl():
    clock = Clock()
    reader, fetch = _reader("all", clock=clock)
    assert await reader.mode() == "all"
    fetch.value = "off"
    clock.now += CACHE_TTL_SECONDS - 1
    assert await reader.mode() == "all"
    clock.now += 2
    assert await reader.mode() == "off"
    assert len(fetch.calls) == 2


async def test_unknown_is_cached_only_briefly():
    clock = Clock()
    reader, fetch = _reader("all", error=RuntimeError("throttled"), clock=clock)
    assert await reader.mode() == "unknown"
    clock.now += UNKNOWN_TTL_SECONDS - 1
    assert await reader.mode() == "unknown"
    assert len(fetch.calls) == 1  # no SSM call per chat turn while it is down

    fetch.error = None
    clock.now += 2
    assert await reader.mode() == "all"
    assert len(fetch.calls) == 2
    assert UNKNOWN_TTL_SECONDS <= 30 < CACHE_TTL_SECONDS


async def test_slow_parameter_read_times_out_to_unknown():
    async def slow(_name):
        await asyncio.sleep(5)
        return "all"

    reader = CaptureModeReader(fetch=slow, stage="s", clock=Clock(), timeout=0.01)
    assert await reader.mode() == "unknown"


async def test_gate_reports_unknown_separately_from_deny():
    reader, _ = _reader(error=RuntimeError("down"))
    gate = CaptureGate(reader, is_tester=lambda _u: True)
    assert await gate.decide("u1") == "unknown"
    assert await gate.allows("u1") is False


# ── enqueue ──────────────────────────────────────────────────────────────


async def test_enqueues_one_id_only_message_when_mode_is_all():
    send = FakeSend()
    enq = _enqueuer("all", send=send)
    assert await _enqueue(enq) is True
    assert len(send.bodies) == 1
    msg = CaptureMessage.from_body(send.bodies[0])
    assert (msg.user_id, msg.conversation_id, msg.source_id, msg.message_ts) == (
        "u1",
        "c1",
        "m1",
        TS,
    )


async def test_enqueue_latency_is_logged(caplog):
    """The send is on the chat request path; its cost must be visible."""
    with caplog.at_level("INFO"):
        assert await _enqueue(_enqueuer("all", send=FakeSend())) is True
    assert re.search(
        r"pattern capture enqueued: source=m1 v1 elapsed_ms=\d+", caplog.text
    )


async def test_mode_off_sends_nothing():
    send = FakeSend()
    assert await _enqueue(_enqueuer("off", send=send)) is False
    assert send.bodies == []


async def test_mode_testers_only_sends_for_testers():
    send = FakeSend()
    enq = _enqueuer("testers", send=send)
    assert await _enqueue(enq, user="someone") is False
    assert await _enqueue(enq, user="tester") is True
    assert len(send.bodies) == 1


async def test_send_failure_is_logged_not_raised(caplog):
    enq = _enqueuer("all", send=FakeSend(error=RuntimeError("boom")))
    assert await _enqueue(enq) is False
    assert "pattern capture enqueue failed" in caplog.text
    assert "RuntimeError" in caplog.text


async def test_slow_send_is_abandoned_within_the_budget():
    enq = _enqueuer("all", send=FakeSend(delay=5), timeout=0.01)
    assert await _enqueue(enq) is False


async def test_unknown_mode_skips_the_enqueue_without_failing_chat(caplog):
    reader, _ = _reader(error=RuntimeError("down"))
    send = FakeSend()
    enq = CaptureEnqueuer(mode_reader=reader, send=send, is_tester=lambda _u: True)
    assert await _enqueue(enq) is False
    assert send.bodies == []
    assert "pattern capture enqueue failed" not in caplog.text


async def test_invalid_ids_are_not_sent():
    send = FakeSend()
    enq = _enqueuer("all", send=send)
    ok = await enq.enqueue_chat_turn(
        user_id="u1", conversation_id="c1", message_id="m#1", message_ts=TS
    )
    assert ok is False
    assert send.bodies == []


# ── pending marker (final review issue 5) ───────────────────────────────


class FakeMarkers:
    def __init__(self, events: List[str], error: Optional[Exception] = None):
        self.events = events
        self.error = error
        self.records: list = []

    async def mark_pending(self, record) -> bool:
        if self.error:
            raise self.error
        self.events.append("mark")
        self.records.append(record)
        return True


class OrderedSend(FakeSend):
    def __init__(self, events: List[str], **kw):
        super().__init__(**kw)
        self.events = events

    async def __call__(self, body: str) -> None:
        await super().__call__(body)
        self.events.append("send")


def _marking_enqueuer(mode="all", markers_error=None, send_error=None):
    events: List[str] = []
    markers = FakeMarkers(events, error=markers_error)
    send = OrderedSend(events, error=send_error)
    reader, _ = _reader(mode)
    enq = CaptureEnqueuer(
        mode_reader=reader, send=send, is_tester=lambda _u: True, markers=markers
    )
    return enq, markers, send, events


async def test_pending_marker_is_written_before_the_message_is_sent():
    """Before, so a fast consumer's result can never be overwritten by it."""
    enq, markers, send, events = _marking_enqueuer()
    assert await _enqueue(enq) is True
    assert events == ["mark", "send"]
    [rec] = markers.records
    assert (rec.status, rec.source_id, rec.source_version) == ("pending", "m1", 1)
    assert (rec.conversation_id, rec.message_ts) == ("c1", TS)
    assert rec.observed_at == CaptureMessage.from_body(send.bodies[0]).observed_at


async def test_marker_failure_still_sends_and_never_raises(caplog):
    enq, _m, send, _e = _marking_enqueuer(markers_error=RuntimeError("ddb"))
    assert await _enqueue(enq) is True
    assert len(send.bodies) == 1
    assert "pattern capture pending marker failed" in caplog.text


@pytest.mark.parametrize("mode", ["off", "unknown-ssm"])
async def test_no_marker_when_capture_is_not_on(mode):
    events: List[str] = []
    markers = FakeMarkers(events)
    if mode == "off":
        reader, _ = _reader("off")
    else:
        reader, _ = _reader(error=RuntimeError("down"))
    enq = CaptureEnqueuer(
        mode_reader=reader, send=FakeSend(), is_tester=lambda _u: True, markers=markers
    )
    assert await _enqueue(enq) is False
    assert markers.records == []
