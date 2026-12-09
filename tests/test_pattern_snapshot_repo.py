"""PatternSnapshotRepo: immutable, versioned rr-1.1 snapshots (handoff §7, §13)."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from src.app.repositories.pattern_snapshot_repo import (
    PatternSnapshotRepo,
    PublishedSnapshot,
)
from src.app.services.patterns.contract import SnapshotV11
from tests._fakes.fake_dynamodb import FakeAioSession, FakeTable

pytestmark = pytest.mark.asyncio

TABLE = "mc_pattern_snapshots-test"
NOW = datetime(2026, 9, 28, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def table() -> FakeTable:
    return FakeTable(primary_key=["user_id", "sk"])


@pytest.fixture
def repo(table: FakeTable, monkeypatch: pytest.MonkeyPatch) -> PatternSnapshotRepo:
    monkeypatch.setenv("DYNAMODB_PATTERN_SNAPSHOTS_TABLE", TABLE)
    return PatternSnapshotRepo(session=FakeAioSession({TABLE: table}))


def _published(snapshot_id: str, version: int, prev=None, h="h1") -> PublishedSnapshot:
    snap = SnapshotV11(
        snapshot_id=snapshot_id,
        config_version="rr-1.1",
        generated_at=NOW,
        observed_through=None,
        status="insufficient_evidence",
        analysis_status="complete",
        motif_session=None,
        loops=[],
    )
    return PublishedSnapshot(
        snapshot=snap, content_hash=h, version=version, previous_snapshot_id=prev
    )


async def test_no_current_snapshot(repo):
    assert await repo.get_current("u1") is None


async def test_publish_first_then_read_back(repo):
    first = _published("snap_a", 1)
    assert await repo.publish("u1", first, expected_version=None) is True
    current = await repo.get_current("u1")
    assert current == first
    assert await repo.get("u1", "snap_a") == first


async def test_publish_requires_expected_version(repo):
    await repo.publish("u1", _published("snap_a", 1), expected_version=None)
    # A second "first" publish lost the race.
    assert (
        await repo.publish("u1", _published("snap_x", 1), expected_version=None)
        is False
    )
    # Stale expectation.
    assert (
        await repo.publish("u1", _published("snap_b", 2), expected_version=0) is False
    )
    assert (await repo.get_current("u1")).snapshot.snapshot_id == "snap_a"
    # Correct expectation.
    second = _published("snap_b", 2, prev="snap_a", h="h2")
    assert await repo.publish("u1", second, expected_version=1) is True
    assert (await repo.get_current("u1")) == second


async def test_history_is_kept_and_immutable(repo):
    first = _published("snap_a", 1)
    await repo.publish("u1", first, expected_version=None)
    await repo.publish("u1", _published("snap_b", 2, prev="snap_a"), expected_version=1)
    assert await repo.get("u1", "snap_a") == first
    assert await repo.get("u1", "snap_missing") is None


async def test_history_rows_carry_ttl_pointer_does_not(repo, table):
    await repo.publish("u1", _published("snap_a", 1), expected_version=None)
    items = {i["sk"]: i for i in (await table.scan())["Items"]}
    assert "ttl" not in items["current"]
    assert int(items["snap#snap_a"]["ttl"]) > int(NOW.timestamp())


async def test_users_are_isolated(repo):
    await repo.publish("u1", _published("snap_a", 1), expected_version=None)
    assert await repo.get_current("u2") is None
    assert await repo.get("u2", "snap_a") is None


async def test_delete_for_user(repo):
    await repo.publish("u1", _published("snap_a", 1), expected_version=None)
    await repo.publish("u1", _published("snap_b", 2), expected_version=1)
    await repo.publish("u2", _published("snap_c", 1), expected_version=None)
    assert await repo.delete_for_user("u1") == 3
    assert await repo.get_current("u1") is None
    assert await repo.get_current("u2") is not None


# ── invalidation after evidence deletion (M1) ─────────────────────────────


async def test_invalidate_hides_the_pointer_from_readers(repo):
    first = _published("snap_a", 1)
    await repo.publish("u1", first, expected_version=None)

    await repo.invalidate("u1")

    # Pointer-only readers (chat preflight) never see patterns built from
    # deleted evidence.
    assert await repo.get_current("u1") is None
    pointer = await repo.get_pointer("u1")
    assert pointer is not None and pointer.invalidated is True
    # The last published snapshot is kept for the chain and trends; the
    # pointer version moved so older publishers lose their compare-and-set.
    assert pointer.snapshot.snapshot == first.snapshot
    assert pointer.snapshot.content_hash == first.content_hash
    assert pointer.version == 2


async def test_invalidate_fences_a_publisher_that_read_before_it(repo):
    await repo.publish("u1", _published("snap_a", 1), expected_version=None)
    await repo.invalidate("u1")
    # A build from before the deletion loses its compare-and-set.
    assert (
        await repo.publish("u1", _published("snap_b", 2), expected_version=1) is False
    )
    assert await repo.get_current("u1") is None


async def test_invalidate_without_a_pointer_fences_a_first_publish(repo):
    await repo.invalidate("u1")
    assert await repo.get_current("u1") is None
    assert (
        await repo.publish("u1", _published("snap_a", 1), expected_version=None)
        is False
    )
    pointer = await repo.get_pointer("u1")
    assert pointer is not None and pointer.snapshot is None and pointer.version == 1


async def test_publish_after_invalidation_makes_the_pointer_readable(repo):
    await repo.publish("u1", _published("snap_a", 1), expected_version=None)
    await repo.invalidate("u1")
    fresh = _published("snap_b", 3, prev="snap_a", h="h2")
    assert await repo.publish("u1", fresh, expected_version=2) is True
    assert await repo.get_current("u1") == fresh
    assert (await repo.get_pointer("u1")).invalidated is False


async def test_invalidate_is_repeatable(repo):
    await repo.publish("u1", _published("snap_a", 1), expected_version=None)
    await repo.invalidate("u1")
    await repo.invalidate("u1")
    pointer = await repo.get_pointer("u1")
    assert pointer.invalidated is True and pointer.version == 3
    assert await repo.get_current("u2") is None
