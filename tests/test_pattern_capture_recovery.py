"""Retry recovery for a failed or stuck analysis (final review issue 5).

GET /echo/snapshot with ``analysis_status: error`` (the app's Retry re-reads
the snapshot) re-enqueues the user's newest source: once per concurrent burst
(conditional marker flip), at most once per user per interval, at most N
times per source, only while capture is on, and never failing the read.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import List, Optional

import pytest

from src.app.models.pattern_observation import SourceRecord
from src.app.repositories.pattern_observation_repo import PatternObservationRepo
from src.app.services.patterns.capture.message import CaptureMessage
from src.app.services.patterns.capture.mode import CaptureGate, CaptureMode
from src.app.services.patterns.capture.recovery import AnalysisRecovery
from src.app.services.patterns.config import load_scoring_config
from src.app.services.patterns.contract import SnapshotV11
from src.app.services.patterns.snapshot_service import PatternSnapshotService
from tests._contracts.app_parse_snapshot import parse_snapshot
from tests._fakes.fake_dynamodb import FakeAioSession, FakeTable

pytestmark = pytest.mark.asyncio

TABLE = "mc_pattern_observations-test"
UTC = timezone.utc
NOW = datetime(2026, 9, 28, 12, 0, tzinfo=UTC)
SAID = NOW - timedelta(hours=1)
TS = "2026-09-28T11:00:00.000000Z"
CFG = load_scoring_config()


class FixedMode:
    def __init__(self, mode: CaptureMode):
        self.value = mode

    async def mode(self) -> CaptureMode:
        return self.value


class FakeSend:
    def __init__(self, error: Optional[Exception] = None):
        self.bodies: List[str] = []
        self.error = error

    async def __call__(self, body: str) -> None:
        if self.error:
            raise self.error
        self.bodies.append(body)


@pytest.fixture
def repo(monkeypatch) -> PatternObservationRepo:
    monkeypatch.setenv("DYNAMODB_PATTERN_OBSERVATIONS_TABLE", TABLE)
    return PatternObservationRepo(
        session=FakeAioSession({TABLE: FakeTable(primary_key=["user_id", "sk"])})
    )


def _recovery(repo, send=None, mode: CaptureMode = "all", **kw) -> AnalysisRecovery:
    return AnalysisRecovery(
        repo=repo,
        gate=CaptureGate(FixedMode(mode), is_tester=lambda _u: True),
        send=send or FakeSend(),
        cfg=CFG,
        **kw,
    )


async def _failed(repo, *, retries=0, ids=True, at=SAID, source="m1"):
    rec = SourceRecord(
        user_id="u1",
        source_id=source,
        source_version=1,
        source_type="chat",
        observed_at=at,
        status="error",
        observation_count=0,
        extractor_version="rr-1.1",
        processed_at=at + timedelta(seconds=5),
        error_code="model_error",
        conversation_id="c1" if ids else "",
        message_ts=TS if ids else "",
        retry_count=retries,
    )
    await repo.save_source_result(rec, [])


async def _snapshot(repo) -> SnapshotV11:
    return await PatternSnapshotService(repo).build("u1", now=NOW)


async def _marker(repo, source="m1"):
    return await repo.get_source("u1", SAID, source, 1)


async def test_error_is_requeued_and_reported_pending(repo):
    await _failed(repo)
    send = FakeSend()
    snap = await _snapshot(repo)
    assert snap.analysis_status == "error"

    out = await _recovery(repo, send).apply("u1", snap, NOW)

    assert out.analysis_status == "pending"
    parse_snapshot(out.model_dump(mode="json"))  # still the app's contract
    assert out.snapshot_id == snap.snapshot_id and out.loops == snap.loops
    [body] = send.bodies
    msg = CaptureMessage.from_body(body)
    assert (msg.user_id, msg.source_id, msg.conversation_id, msg.message_ts) == (
        "u1",
        "m1",
        "c1",
        TS,
    )
    marker = await _marker(repo)
    assert marker is not None and (marker.status, marker.retry_count) == (
        "pending",
        1,
    )
    # And the next plain read agrees.
    assert (await _snapshot(repo)).analysis_status == "pending"


async def test_complete_and_pending_are_left_alone(repo):
    send = FakeSend()
    snap = await _snapshot(repo)
    assert snap.analysis_status == "complete"
    assert (await _recovery(repo, send).apply("u1", snap, NOW)) == snap
    assert send.bodies == []


async def test_stuck_pending_past_the_timeout_is_requeued(repo):
    old = NOW - timedelta(minutes=CFG.analysis_pending_timeout_minutes + 5)
    await repo.mark_pending(
        SourceRecord.pending(
            user_id="u1",
            source_id="m1",
            source_version=1,
            source_type="chat",
            observed_at=old,
            marked_at=old,
            conversation_id="c1",
            message_ts=TS,
        )
    )
    send = FakeSend()
    snap = await _snapshot(repo)
    assert snap.analysis_status == "error"
    out = await _recovery(repo, send).apply("u1", snap, NOW)
    assert out.analysis_status == "pending"
    assert len(send.bodies) == 1


async def test_retry_is_rate_limited_per_user(repo):
    await _failed(repo)
    send = FakeSend()
    recovery = _recovery(repo, send)
    await recovery.apply("u1", await _snapshot(repo), NOW)

    # The requeued extraction fails again quickly; an immediate second Retry
    # must not enqueue again.
    await _failed(repo, retries=1)
    soon = NOW + timedelta(seconds=CFG.analysis_retry_min_interval_seconds - 1)
    out = await recovery.apply("u1", await _snapshot(repo), soon)
    assert out.analysis_status == "error"
    assert len(send.bodies) == 1

    later = NOW + timedelta(seconds=CFG.analysis_retry_min_interval_seconds + 1)
    out = await recovery.apply("u1", await _snapshot(repo), later)
    assert out.analysis_status == "pending"
    assert len(send.bodies) == 2


async def test_concurrent_retries_enqueue_once(repo):
    await _failed(repo)
    send = FakeSend()
    snap = await _snapshot(repo)
    recoveries = [_recovery(repo, send) for _ in range(5)]
    await asyncio.gather(*(r.apply("u1", snap, NOW) for r in recoveries))
    assert len(send.bodies) == 1


async def test_retries_per_source_are_capped(repo):
    await _failed(repo, retries=CFG.analysis_retry_max_per_source)
    send = FakeSend()
    out = await _recovery(repo, send).apply("u1", await _snapshot(repo), NOW)
    assert out.analysis_status == "error"
    assert send.bodies == []


@pytest.mark.parametrize("mode", ["off", "unknown"])
async def test_no_retry_while_capture_is_not_on(repo, mode):
    await _failed(repo)
    send = FakeSend()
    out = await _recovery(repo, send, mode=mode).apply("u1", await _snapshot(repo), NOW)
    assert out.analysis_status == "error"
    assert send.bodies == []
    marker = await _marker(repo)
    assert marker is not None and marker.status == "error"


async def test_failed_send_restores_the_error(repo):
    await _failed(repo)
    out = await _recovery(repo, FakeSend(error=RuntimeError("sqs"))).apply(
        "u1", await _snapshot(repo), NOW
    )
    assert out.analysis_status == "error"
    marker = await _marker(repo)
    assert marker is not None
    assert (marker.status, marker.retry_count) == ("error", 1)


async def test_marker_without_ids_is_not_requeued(repo):
    await _failed(repo, ids=False)
    send = FakeSend()
    out = await _recovery(repo, send).apply("u1", await _snapshot(repo), NOW)
    assert out.analysis_status == "error"
    assert send.bodies == []


async def test_recovery_never_fails_the_read(repo, monkeypatch, caplog):
    await _failed(repo)
    snap = await _snapshot(repo)

    async def boom(*_a, **_k):
        raise RuntimeError("ddb down")

    monkeypatch.setattr(repo, "load_window", boom)
    out = await _recovery(repo).apply("u1", snap, NOW)
    assert out == snap
    assert "analysis retry failed" in caplog.text
    assert "u1" not in caplog.text.split("analysis retry failed", 1)[1].split("\n")[0]


# ── telemetry (M4): recovery runs on every GET that sees 'error' ──────────


async def test_enqueued_retry_emits_its_metric_event(repo, caplog):
    from src.app.services.patterns.capture.recovery import RETRY_ENQUEUED_EVENT

    caplog.set_level("INFO")
    await _failed(repo)
    await _recovery(repo).apply("u1", await _snapshot(repo), NOW)
    [line] = [
        r.getMessage() for r in caplog.records if RETRY_ENQUEUED_EVENT in r.getMessage()
    ]
    assert "source=m1" in line and "retry=1" in line
    assert "u1" not in line  # ids only, never the user (handoff §14)


async def test_exhausted_retries_emit_their_metric_event(repo, caplog):
    from src.app.services.patterns.capture.recovery import RETRY_EXHAUSTED_EVENT

    caplog.set_level("INFO")
    await _failed(repo, retries=CFG.analysis_retry_max_per_source)
    await _recovery(repo).apply("u1", await _snapshot(repo), NOW)
    [line] = [
        r.getMessage()
        for r in caplog.records
        if RETRY_EXHAUSTED_EVENT in r.getMessage()
    ]
    assert "source=m1" in line


def test_retry_events_feed_alarmable_metrics():
    from pathlib import Path

    import yaml

    from src.app.services.patterns.capture.recovery import (
        RETRY_ENQUEUED_EVENT,
        RETRY_EXHAUSTED_EVENT,
    )
    from tests.test_serverless_data_protection import _CfnLoader

    template = yaml.load(
        (Path(__file__).resolve().parent.parent / "serverless.yml").read_text(),
        Loader=_CfnLoader,
    )
    filters = {
        r["Properties"]["FilterPattern"]: r["Properties"]
        for r in template["resources"]["Resources"].values()
        if r.get("Type") == "AWS::Logs::MetricFilter"
    }
    for event, metric in (
        (RETRY_ENQUEUED_EVENT, "PatternAnalysisRetryEnqueued"),
        (RETRY_EXHAUSTED_EVENT, "PatternAnalysisRetryExhausted"),
    ):
        props = filters[f'"{event}"']
        assert (
            props["LogGroupName"]
            == "/aws/lambda/${self:service}-${self:provider.stage}-api"
        )
        (transform,) = props["MetricTransformations"]
        assert transform["MetricName"] == metric
        assert transform["MetricNamespace"] == "MirrorCollective"
