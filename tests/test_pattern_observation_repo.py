"""PatternObservationRepo (handoff §4 storage rules, §13 record types)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src.app.models.pattern_observation import ObservationRecord, SourceRecord
from src.app.repositories.pattern_observation_repo import PatternObservationRepo
from tests._fakes.fake_dynamodb import FakeAioSession, FakeTable

pytestmark = pytest.mark.asyncio

TABLE = "mc_pattern_observations-test"
UTC = timezone.utc
AT = datetime(2026, 9, 28, 12, 0, tzinfo=UTC)


@pytest.fixture
def table() -> FakeTable:
    return FakeTable(primary_key=["user_id", "sk"])


@pytest.fixture
def repo(table: FakeTable, monkeypatch: pytest.MonkeyPatch) -> PatternObservationRepo:
    monkeypatch.setenv("DYNAMODB_PATTERN_OBSERVATIONS_TABLE", TABLE)
    return PatternObservationRepo(session=FakeAioSession({TABLE: table}))


def _obs(family="overwhelm", version=1, source="msg_1", at=AT, user="u1", level=3):
    return ObservationRecord(
        user_id=user,
        source_id=source,
        source_version=version,
        source_type="chat",
        observed_at=at,
        loop_family=family,
        raw_level=level,
        confidence=0.93,
        evidence_start=0,
        evidence_end=125,
        pattern_tags=["overload"],
        rationale="Multiple demands",
        extractor_version="rr-1.1",
        config_version="rr-1.1",
    )


def _src(version=1, source="msg_1", at=AT, user="u1", count=1, status="complete"):
    return SourceRecord(
        user_id=user,
        source_id=source,
        source_version=version,
        source_type="chat",
        observed_at=at,
        status=status,
        observation_count=count,
        extractor_version="rr-1.1",
        processed_at=at + timedelta(seconds=3),
    )


async def test_save_and_list_round_trip(repo):
    written = await repo.save_source_result(_src(), [_obs()])
    assert written is True
    rows = await repo.list_active_since("u1", AT - timedelta(days=14))
    assert len(rows) == 1
    o = rows[0]
    assert (o.loop_family, o.raw_level, o.confidence) == ("overwhelm", 3, 0.93)
    assert o.observed_at == AT
    assert o.pattern_tags == ["overload"]


async def test_source_marker_records_processing(repo):
    await repo.save_source_result(_src(count=0), [])
    src = await repo.get_source("u1", AT, "msg_1", 1)
    assert src is not None
    assert src.status == "complete"
    assert src.observation_count == 0
    assert await repo.list_active_since("u1", AT - timedelta(days=1)) == []


async def test_replay_of_same_source_version_adds_nothing(repo):
    await repo.save_source_result(_src(), [_obs()])
    await repo.save_source_result(_src(), [_obs()])
    rows = await repo.list_active_since("u1", AT - timedelta(days=14))
    assert len(rows) == 1


async def test_one_observation_per_family_per_source_version(repo):
    with pytest.raises(ValueError):
        await repo.save_source_result(_src(count=2), [_obs(), _obs()])


async def test_edit_supersedes_earlier_version(repo):
    await repo.save_source_result(_src(1), [_obs(version=1, level=3)])
    await repo.save_source_result(_src(2), [_obs(version=2, level=1)])
    rows = await repo.list_active_since("u1", AT - timedelta(days=14))
    assert [(r.source_version, r.raw_level) for r in rows] == [(2, 1)]


async def test_late_older_version_cannot_overwrite_newer(repo):
    await repo.save_source_result(_src(2), [_obs(version=2, level=1)])
    written = await repo.save_source_result(_src(1), [_obs(version=1, level=4)])
    assert written is False
    rows = await repo.list_active_since("u1", AT - timedelta(days=14))
    assert [(r.source_version, r.raw_level) for r in rows] == [(2, 1)]


async def test_delete_removes_contribution_and_blocks_resurrection(repo, table):
    await repo.save_source_result(_src(), [_obs(), _obs(family="pressure")])
    removed = await repo.delete_source("u1", AT, "msg_1")
    assert removed == 2
    assert await repo.list_active_since("u1", AT - timedelta(days=14)) == []
    # A queued result for the deleted source arrives late.
    assert await repo.save_source_result(_src(3), [_obs(version=3)]) is False
    assert await repo.list_active_since("u1", AT - timedelta(days=14)) == []


async def test_list_respects_since_and_user(repo):
    old = AT - timedelta(days=20)
    await repo.save_source_result(
        _src(source="old", at=old), [_obs(source="old", at=old)]
    )
    await repo.save_source_result(_src(), [_obs()])
    await repo.save_source_result(_src(user="u2"), [_obs(user="u2")])
    rows = await repo.list_active_since("u1", AT - timedelta(days=14))
    assert [r.source_id for r in rows] == ["msg_1"]


async def test_error_marker_is_not_a_zero_observation(repo):
    await repo.save_source_result(_src(status="error", count=0), [])
    src = await repo.get_source("u1", AT, "msg_1", 1)
    assert src.status == "error"
    assert await repo.list_active_since("u1", AT - timedelta(days=1)) == []


async def test_error_marker_can_be_retried(repo):
    await repo.save_source_result(_src(status="error", count=0), [])
    assert await repo.save_source_result(_src(), [_obs()]) is True
    assert len(await repo.list_active_since("u1", AT - timedelta(days=1))) == 1


async def test_delete_for_user_wipes_everything(repo, table):
    await repo.save_source_result(_src(), [_obs()])
    await repo.save_source_result(_src(user="u2"), [_obs(user="u2")])
    await repo.delete_for_user("u1")
    assert await repo.list_active_since("u1", AT - timedelta(days=30)) == []
    assert len(await repo.list_active_since("u2", AT - timedelta(days=30))) == 1


async def test_rejects_naive_timestamp():
    with pytest.raises(ValueError):
        _obs(at=datetime(2026, 9, 28, 12, 0))


async def test_rejects_out_of_range_values():
    with pytest.raises(ValueError):
        _obs(level=5)
    with pytest.raises(ValueError):
        ObservationRecord(**{**_obs().model_dump(), "confidence": 1.2})
    with pytest.raises(ValueError):
        ObservationRecord(
            **{**_obs().model_dump(), "evidence_start": 9, "evidence_end": 3}
        )


# ── account erasure (handoff §14 "User edits deletes or resets") ─────────


async def test_erase_user_removes_rows_and_blocks_late_results(repo):
    await repo.save_source_result(_src(), [_obs()])
    await repo.save_source_result(_src(user="u2"), [_obs(user="u2")])

    removed = await repo.erase_user("u1")

    assert removed == 2  # observation + source marker
    assert await repo.is_user_erased("u1") is True
    assert await repo.list_active_since("u1", AT - timedelta(days=30)) == []
    # A result queued before the account was deleted arrives afterwards.
    late = _src(source="msg_2")
    assert await repo.save_source_result(late, [_obs(source="msg_2")]) is False
    assert await repo.list_active_since("u1", AT - timedelta(days=30)) == []
    # Other users are untouched.
    assert await repo.is_user_erased("u2") is False
    assert len(await repo.list_active_since("u2", AT - timedelta(days=30))) == 1


async def test_erase_user_is_idempotent(repo):
    await repo.save_source_result(_src(), [_obs()])
    await repo.erase_user("u1")
    assert await repo.erase_user("u1") == 0
    assert await repo.is_user_erased("u1") is True
