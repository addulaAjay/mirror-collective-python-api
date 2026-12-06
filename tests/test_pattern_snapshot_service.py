"""Stored observations → scored rr-1.1 snapshot (handoff §5–§7)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src.app.models.pattern_observation import ObservationRecord, SourceRecord
from src.app.repositories.pattern_observation_repo import PatternObservationRepo
from src.app.services.patterns.snapshot_service import PatternSnapshotService
from tests._fakes.fake_dynamodb import FakeAioSession, FakeTable

pytestmark = pytest.mark.asyncio

TABLE = "mc_pattern_observations-test"
NOW = datetime(2026, 9, 28, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def repo(monkeypatch) -> PatternObservationRepo:
    monkeypatch.setenv("DYNAMODB_PATTERN_OBSERVATIONS_TABLE", TABLE)
    table = FakeTable(primary_key=["user_id", "sk"])
    return PatternObservationRepo(session=FakeAioSession({TABLE: table}))


async def _say(repo, *, days_ago, family, level, conf=0.9, source=None, user="u1"):
    at = NOW - timedelta(days=days_ago, hours=1)
    sid = source or f"m{days_ago}{family}"
    obs = ObservationRecord(
        user_id=user,
        source_id=sid,
        source_version=1,
        source_type="chat",
        observed_at=at,
        loop_family=family,
        raw_level=level,
        confidence=conf,
        evidence_start=0,
        evidence_end=10,
        pattern_tags=[],
        rationale="",
        extractor_version="rr-1.1",
        config_version="rr-1.1",
    )
    src = SourceRecord(
        user_id=user,
        source_id=sid,
        source_version=1,
        source_type="chat",
        observed_at=at,
        status="complete",
        observation_count=1,
        extractor_version="rr-1.1",
        processed_at=at,
    )
    await repo.save_source_result(src, [obs])


async def test_no_observations_is_insufficient_evidence(repo):
    snap = await PatternSnapshotService(repo).build("u1", now=NOW)
    assert snap.status == "insufficient_evidence"
    assert snap.loops == []


async def test_section6_worked_example_from_storage(repo):
    # Handoff §6: current days levels 3,3,3 (0d,2d,4d); baseline 2,2 (8d,10d).
    for d in (0, 2, 4):
        await _say(repo, days_ago=d, family="overwhelm", level=3)
    for d in (8, 10):
        await _say(repo, days_ago=d, family="overwhelm", level=2)
    snap = await PatternSnapshotService(repo).build("u1", now=NOW)
    assert snap.status == "ready"
    [loop] = snap.loops
    assert loop.loop_family == "overwhelm"
    assert loop.trend_state == "rising"
    assert loop.intensity_label == "high"


async def test_low_confidence_observations_are_ignored(repo):
    await _say(repo, days_ago=0, family="grief", level=4, conf=0.5)
    snap = await PatternSnapshotService(repo).build("u1", now=NOW)
    assert snap.status == "insufficient_evidence"


async def test_deleted_source_no_longer_counts(repo):
    await _say(repo, days_ago=0, family="grief", level=3, source="gone")
    await repo.delete_source("u1", NOW - timedelta(hours=1), "gone")
    snap = await PatternSnapshotService(repo).build("u1", now=NOW)
    assert snap.loops == []


async def test_other_users_do_not_leak(repo):
    await _say(repo, days_ago=0, family="grief", level=3, user="u2")
    snap = await PatternSnapshotService(repo).build("u1", now=NOW)
    assert snap.loops == []


async def test_recently_changed_uses_previous_snapshot(repo):
    await _say(repo, days_ago=0, family="pressure", level=2)
    svc = PatternSnapshotService(repo)
    first = await svc.build("u1", now=NOW)
    second = await svc.build("u1", now=NOW, previous=first)
    assert first.loops[0].recently_changed is False
    assert second.loops[0].recently_changed is False
    await _say(repo, days_ago=0, family="grief", level=3, source="new")
    third = await svc.build("u1", now=NOW, previous=second)
    changed = {loop.loop_family: loop.recently_changed for loop in third.loops}
    assert changed == {"pressure": False, "grief": True}
