"""Stored observations → scored rr-1.1 snapshot (handoff §5–§7)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src.app.models.pattern_observation import ObservationRecord, SourceRecord
from src.app.repositories.pattern_observation_repo import PatternObservationRepo
from src.app.repositories.pattern_snapshot_repo import PatternSnapshotRepo
from src.app.services.patterns.contract import MotifSession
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


# ── evidence window (handoff §5: windows are anchored at the family's t) ──


async def test_baseline_window_reaches_back_from_last_seen_not_now(repo):
    # Last seen 3 days ago → baseline is (t−14d, t−7d] = 17..10 days ago.
    # Reading only 14 days back from now would drop 15/16-day-old evidence.
    for d in (3, 4, 5):
        await _say(repo, days_ago=d, family="overwhelm", level=3)
    for d in (11, 15, 16):
        await _say(repo, days_ago=d, family="overwhelm", level=1)
    snap = await PatternSnapshotService(repo).build("u1", now=NOW)
    [loop] = snap.loops
    assert loop.trend_state == "rising"


async def test_all_evidence_older_than_window_is_stale_not_empty(repo):
    await _say(repo, days_ago=40, family="grief", level=3)
    snap = await PatternSnapshotService(repo).build("u1", now=NOW)
    assert snap.status == "stale"
    assert snap.loops == []
    assert snap.observed_through == NOW - timedelta(days=40, hours=1)


async def test_old_low_confidence_evidence_does_not_make_stale(repo):
    await _say(repo, days_ago=40, family="grief", level=3, conf=0.3)
    snap = await PatternSnapshotService(repo).build("u1", now=NOW)
    assert snap.status == "insufficient_evidence"


async def test_stale_inside_window(repo):
    await _say(repo, days_ago=9, family="grief", level=3)
    snap = await PatternSnapshotService(repo).build("u1", now=NOW)
    assert snap.status == "stale"


async def _fail(repo, *, days_ago, source, user="u1"):
    at = NOW - timedelta(days=days_ago, hours=1)
    src = SourceRecord(
        user_id=user,
        source_id=source,
        source_version=1,
        source_type="chat",
        observed_at=at,
        status="error",
        observation_count=0,
        extractor_version="rr-1.1",
        processed_at=at,
        error_code="timeout",
    )
    await repo.save_source_result(src, [])


async def test_latest_extraction_error_reports_analysis_error(repo):
    await _say(repo, days_ago=1, family="pressure", level=3)
    await _fail(repo, days_ago=0, source="broken")
    snap = await PatternSnapshotService(repo).build("u1", now=NOW)
    assert snap.analysis_status == "error"
    # The last valid loops are kept (handoff §14), not replaced by empty.
    assert [loop.loop_family for loop in snap.loops] == ["pressure"]


async def test_error_followed_by_success_is_complete(repo):
    await _fail(repo, days_ago=1, source="broken")
    await _say(repo, days_ago=0, family="pressure", level=3)
    snap = await PatternSnapshotService(repo).build("u1", now=NOW)
    assert snap.analysis_status == "complete"


async def _queue(repo, *, minutes_ago, source="queued", user="u1", marked_ago=None):
    """A source that was enqueued but not processed yet (pending marker)."""
    at = NOW - timedelta(minutes=minutes_ago)
    marked = NOW - timedelta(minutes=minutes_ago if marked_ago is None else marked_ago)
    await repo.mark_pending(
        SourceRecord.pending(
            user_id=user,
            source_id=source,
            source_version=1,
            source_type="chat",
            observed_at=at,
            marked_at=marked,
            conversation_id="c1",
            message_ts=at.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        )
    )


async def test_newest_source_still_queued_reports_pending(repo):
    await _say(repo, days_ago=1, family="pressure", level=3)
    await _queue(repo, minutes_ago=1)
    snap = await PatternSnapshotService(repo).build("u1", now=NOW)
    assert snap.analysis_status == "pending"
    assert [loop.loop_family for loop in snap.loops] == ["pressure"]  # §14 kept


async def test_pending_older_than_the_timeout_is_an_error(repo):
    svc = PatternSnapshotService(repo)
    timeout = svc.cfg.analysis_pending_timeout_minutes
    await _queue(repo, minutes_ago=timeout + 1)
    assert (await svc.build("u1", now=NOW)).analysis_status == "error"
    await _queue(repo, minutes_ago=timeout - 1, source="fresh")
    assert (await svc.build("u1", now=NOW)).analysis_status == "pending"


async def test_pending_timeout_exceeds_worst_case_extraction_and_queue_delay(repo):
    """Lambda timeout (120s) + the backlog alarm threshold (15 min)."""
    cfg = PatternSnapshotService(repo).cfg
    assert cfg.analysis_pending_timeout_minutes * 60 > 120 + 15 * 60


async def test_older_pending_behind_a_newer_result_is_complete(repo):
    await _queue(repo, minutes_ago=90, marked_ago=90)  # stuck, but older
    await _say(repo, days_ago=0, family="pressure", level=3)
    snap = await PatternSnapshotService(repo).build("u1", now=NOW)
    assert snap.analysis_status == "complete"


async def test_pending_does_not_change_snapshot_identity(repo, snapshots):
    await _say(repo, days_ago=0, family="pressure", level=3)
    svc = PatternSnapshotService(repo, snapshots=snapshots)
    before = await svc.current("u1", now=NOW)
    await _queue(repo, minutes_ago=0)
    after = await svc.current("u1", now=NOW)
    assert after.analysis_status == "pending"
    assert after.snapshot_id == before.snapshot_id


# ── publishing: immutable, versioned snapshots ──────────────────────────

SNAP_TABLE = "mc_pattern_snapshots-test"


@pytest.fixture
def snapshots(monkeypatch) -> PatternSnapshotRepo:
    monkeypatch.setenv("DYNAMODB_PATTERN_SNAPSHOTS_TABLE", SNAP_TABLE)
    table = FakeTable(primary_key=["user_id", "sk"])
    return PatternSnapshotRepo(session=FakeAioSession({SNAP_TABLE: table}))


MOTIF = MotifSession(
    id="motif_1", motif_id="spiral", expires_at=NOW + timedelta(hours=20)
)


async def test_current_publishes_once_and_rereads_same_id(repo, snapshots):
    await _say(repo, days_ago=0, family="pressure", level=3)
    svc = PatternSnapshotService(repo, snapshots=snapshots)
    first = await svc.current("u1", now=NOW)
    again = await svc.current("u1", now=NOW + timedelta(minutes=5))
    assert first.snapshot_id.startswith("snap_")
    assert again.snapshot_id == first.snapshot_id
    assert again.generated_at == first.generated_at  # immutable
    stored = await snapshots.get_current("u1")
    assert stored.version == 1


async def test_new_evidence_publishes_new_version(repo, snapshots):
    await _say(repo, days_ago=1, family="pressure", level=3)
    svc = PatternSnapshotService(repo, snapshots=snapshots)
    first = await svc.current("u1", now=NOW)
    await _say(repo, days_ago=0, family="grief", level=3, source="new")
    second = await svc.current("u1", now=NOW)
    assert second.snapshot_id != first.snapshot_id
    stored = await snapshots.get_current("u1")
    assert stored.version == 2
    assert stored.previous_snapshot_id == first.snapshot_id
    assert {lp.loop_family: lp.recently_changed for lp in second.loops} == {
        "pressure": False,
        "grief": True,
    }
    # The earlier version is still resolvable and unchanged.
    assert (await snapshots.get("u1", first.snapshot_id)).snapshot.loops == first.loops


async def test_deleted_evidence_invalidates_current_snapshot(repo, snapshots):
    await _say(repo, days_ago=0, family="grief", level=3, source="gone")
    svc = PatternSnapshotService(repo, snapshots=snapshots)
    first = await svc.current("u1", now=NOW)
    await repo.delete_source("u1", NOW - timedelta(hours=1), "gone")
    second = await svc.current("u1", now=NOW)
    assert second.snapshot_id != first.snapshot_id
    assert second.status == "insufficient_evidence"


async def test_freshness_expiry_publishes_without_new_observation(repo, snapshots):
    await _say(repo, days_ago=0, family="grief", level=3)
    svc = PatternSnapshotService(repo, snapshots=snapshots)
    first = await svc.current("u1", now=NOW)
    later = await svc.current("u1", now=NOW + timedelta(days=8))
    assert later.snapshot_id != first.snapshot_id
    assert later.status == "stale"
    assert later.observed_through == first.observed_through


async def test_motif_session_and_analysis_status_do_not_change_identity(
    repo, snapshots
):
    await _say(repo, days_ago=0, family="grief", level=3)
    svc = PatternSnapshotService(repo, snapshots=snapshots)
    without = await svc.current("u1", now=NOW)
    with_motif = await svc.current("u1", now=NOW, motif_session=MOTIF)
    assert with_motif.snapshot_id == without.snapshot_id
    assert with_motif.motif_session == MOTIF
    assert without.motif_session is None
    await _fail(repo, days_ago=0, source="later")
    errored = await svc.current("u1", now=NOW)
    assert errored.analysis_status == "error"
    assert errored.snapshot_id == without.snapshot_id


async def test_returning_to_earlier_state_is_a_new_version(repo, snapshots):
    """A → B → A must not reuse A's id: snapshot ids are never recycled."""
    await _say(repo, days_ago=0, family="grief", level=3)
    svc = PatternSnapshotService(repo, snapshots=snapshots)
    a1 = await svc.current("u1", now=NOW)
    await _say(repo, days_ago=0, family="pressure", level=3, source="tmp")
    b = await svc.current("u1", now=NOW)
    await repo.delete_source("u1", NOW - timedelta(hours=1), "tmp")
    a2 = await svc.current("u1", now=NOW)
    assert len({a1.snapshot_id, b.snapshot_id, a2.snapshot_id}) == 3


async def test_concurrent_publisher_loses_and_returns_winner(repo, snapshots):
    await _say(repo, days_ago=0, family="grief", level=3)
    svc = PatternSnapshotService(repo, snapshots=snapshots)
    winner = await svc.current("u1", now=NOW)

    class _RacingRepo(PatternSnapshotRepo):
        """Reports "no current snapshot" once, as if read before the winner."""

        def __init__(self, inner):
            self.__dict__.update(inner.__dict__)
            self._raced = False

        async def get_current(self, user_id):
            if not self._raced:
                self._raced = True
                return None
            return await super().get_current(user_id)

    racer = PatternSnapshotService(repo, snapshots=_RacingRepo(snapshots))
    result = await racer.current("u1", now=NOW + timedelta(seconds=1))
    assert result.snapshot_id == winner.snapshot_id
    assert (await snapshots.get_current("u1")).version == 1


async def test_snapshot_never_contains_source_text_or_ids(repo, snapshots):
    await _say(repo, days_ago=0, family="grief", level=3, source="msg-secret-1")
    snap = await PatternSnapshotService(repo, snapshots=snapshots).current(
        "u1", now=NOW
    )
    assert "msg-secret-1" not in snap.model_dump_json()


async def test_invalidated_pointer_is_republished_on_the_next_read(repo, snapshots):
    # Evidence deletion invalidates the pointer even when the rebuilt content
    # happens to match; the next read must make it readable again.
    await _say(repo, days_ago=0, family="grief", level=3)
    svc = PatternSnapshotService(repo, snapshots=snapshots)
    first = await svc.current("u1", now=NOW)
    await snapshots.invalidate("u1")
    assert await snapshots.get_current("u1") is None

    second = await svc.current("u1", now=NOW)

    stored = await snapshots.get_current("u1")
    assert stored is not None and stored.snapshot.snapshot_id == second.snapshot_id
    assert second.loops == first.loops
    assert stored.version == 3  # 1 published, 2 invalidated, 3 republished
    assert stored.previous_snapshot_id == first.snapshot_id


async def test_invalidation_before_any_publish_still_publishes(repo, snapshots):
    await _say(repo, days_ago=0, family="grief", level=3)
    await snapshots.invalidate("u1")
    svc = PatternSnapshotService(repo, snapshots=snapshots)
    snap = await svc.current("u1", now=NOW)
    stored = await snapshots.get_current("u1")
    assert stored is not None and stored.snapshot.snapshot_id == snap.snapshot_id
    assert stored.previous_snapshot_id is None
