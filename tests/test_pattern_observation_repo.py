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


# ── deletion racing a write (§13 no resurrection, §14 deletion rules) ─────


def _inject_before_first_put(repo, monkeypatch, action):
    """Run ``action`` once, after save_source_result's checks, before its puts."""
    original = repo._put_all
    state = {"fired": False}

    async def put_all(items):
        if not state["fired"]:
            state["fired"] = True
            await action()
        await original(items)

    monkeypatch.setattr(repo, "_put_all", put_all)


def _inject_after_puts(repo, monkeypatch, action, after_n_puts=2):
    """Run ``action`` once the writer's rows are stored, before its recheck."""
    original = repo._put_all
    state = {"puts": 0}

    async def put_all(items):
        await original(items)
        state["puts"] += 1
        if state["puts"] == after_n_puts:
            await action()

    monkeypatch.setattr(repo, "_put_all", put_all)


def _observation_rows(table):
    return [i for i in table._items.values() if i.get("kind") == "observation"]


async def test_delete_source_between_check_and_write_leaves_no_observation(
    repo, table, monkeypatch
):
    async def delete():
        await repo.delete_source("u1", AT, "msg_1")

    _inject_before_first_put(repo, monkeypatch, delete)
    written = await repo.save_source_result(_src(), [_obs()])

    assert written is False
    assert _observation_rows(table) == []
    assert await repo.list_active_since("u1", AT - timedelta(days=14)) == []
    assert await repo.get_source("u1", AT, "msg_1", 1) is None


async def test_erase_user_between_check_and_write_leaves_no_observation(
    repo, table, monkeypatch
):
    async def erase():
        await repo.erase_user("u1")

    _inject_before_first_put(repo, monkeypatch, erase)
    written = await repo.save_source_result(_src(), [_obs()])

    assert written is False
    assert [i["sk"] for i in table._items.values()] == ["~erased"]


async def test_delete_after_writer_stored_rows_still_removes_them(
    repo, table, monkeypatch
):
    """Deleter runs after the writer's puts but before its recheck."""

    async def delete():
        await repo.delete_source("u1", AT, "msg_1")

    _inject_after_puts(repo, monkeypatch, delete)
    written = await repo.save_source_result(_src(), [_obs()])

    assert written is False
    assert _observation_rows(table) == []


async def test_delete_source_writes_tombstone_before_reading_rows(repo, table):
    await repo.save_source_result(_src(), [_obs()])
    order = []
    original_put, original_query = repo._put_all, repo._query

    async def put_all(items):
        order.append("put")
        await original_put(items)

    async def query(cond):
        order.append("query")
        return await original_query(cond)

    repo._put_all, repo._query = put_all, query
    await repo.delete_source("u1", AT, "msg_1")
    assert order[:2] == ["put", "query"]


async def test_erase_user_writes_marker_before_deleting(repo, table):
    await repo.save_source_result(_src(), [_obs()])
    seen = []
    original_delete = repo._delete_keys

    async def delete_keys(user_id, sks):
        seen.append(("~erased" in {i["sk"] for i in table._items.values()}, sks))
        await original_delete(user_id, sks)

    repo._delete_keys = delete_keys
    await repo.erase_user("u1")
    assert seen and seen[0][0] is True


async def test_erase_user_deletes_many_rows(repo, table):
    for n in range(60):
        await repo.save_source_result(_src(source=f"m{n}"), [_obs(source=f"m{n}")])
    assert await repo.erase_user("u1") == 120
    assert [i["sk"] for i in table._items.values()] == ["~erased"]


async def test_queries_are_strongly_consistent(repo, table):
    await repo.save_source_result(_src(), [_obs()])
    queries = [kw for name, kw in table.read_calls if name == "query"]
    assert queries and all(kw.get("ConsistentRead") is True for kw in queries)


# ── B6 read paths over B4 deletion markers (final review issue 1) ──────────


def _marker_rows(table):
    """A tombstone for a deleted source and the account-erasure marker."""
    from src.app.models.pattern_observation import (
        ERASED_SK,
        TOMBSTONE_SUFFIX,
        source_prefix,
    )

    tombstone = source_prefix(AT, "msg_gone") + TOMBSTONE_SUFFIX
    table._items[("u1", tombstone)] = {
        "user_id": "u1",
        "sk": tombstone,
        "kind": "tombstone",
        "deleted_at": "2026-09-28T12:00:05.000000Z",
    }
    table._items[("u1", ERASED_SK)] = {
        "user_id": "u1",
        "sk": ERASED_SK,
        "kind": "erased",
        "erased_at": "2026-09-28T12:00:06.000000Z",
    }


async def test_load_window_ignores_tombstone_and_erased_rows(repo, table):
    _marker_rows(table)
    window = await repo.load_window("u1", AT - timedelta(days=14))
    assert window.observations == ()
    assert window.sources == ()


async def test_load_window_after_delete_and_erase_returns_no_observations(repo):
    await repo.save_source_result(_src(), [_obs()])
    await repo.save_source_result(
        _src(source="msg_2", at=AT + timedelta(minutes=1)),
        [_obs(source="msg_2", at=AT + timedelta(minutes=1))],
    )
    await repo.delete_source("u1", AT, "msg_1")
    await repo.erase_user("u1")
    window = await repo.load_window("u1", AT - timedelta(days=14))
    assert window.observations == ()
    assert window.sources == ()


async def test_load_window_reads_strongly_consistent(repo, table):
    await repo.load_window("u1", AT - timedelta(days=14))
    assert table.read_calls
    assert all(kw.get("ConsistentRead") is True for _, kw in table.read_calls)


async def test_latest_observation_before_reads_strongly_consistent(repo, table):
    await repo.save_source_result(_src(), [_obs()])
    table.read_calls.clear()
    found = await repo.latest_observation_before("u1", AT + timedelta(days=30), 0.5)
    assert found is not None and found.source_id == "msg_1"
    assert table.read_calls
    assert all(kw.get("ConsistentRead") is True for _, kw in table.read_calls)


async def test_latest_observation_before_skips_marker_rows(repo, table):
    await repo.save_source_result(_src(), [_obs()])
    await repo.delete_source("u1", AT, "msg_1")
    _marker_rows(table)
    assert (
        await repo.latest_observation_before("u1", AT + timedelta(days=30), 0.0) is None
    )


# ── analysis pending markers and recovery (final review issue 5) ──────────


def _pending(source="msg_1", at=AT, user="u1", marked=None):
    return SourceRecord.pending(
        user_id=user,
        source_id=source,
        source_version=1,
        source_type="chat",
        observed_at=at,
        marked_at=marked or at + timedelta(seconds=1),
        conversation_id="c1",
        message_ts="2026-09-28T12:00:00.000000Z",
    )


async def test_pending_marker_is_listed_as_a_pending_source(repo):
    assert await repo.mark_pending(_pending()) is True
    window = await repo.load_window("u1", AT - timedelta(days=1))
    [src] = window.sources
    assert (src.status, src.conversation_id, src.retry_count) == ("pending", "c1", 0)
    assert window.observations == ()


async def test_pending_marker_never_overwrites_a_processed_marker(repo):
    await repo.save_source_result(_src(), [_obs()])
    assert await repo.mark_pending(_pending()) is False
    marker = await repo.get_source("u1", AT, "msg_1", 1)
    assert marker is not None and marker.status == "complete"


async def test_processed_result_replaces_the_pending_marker(repo):
    await repo.mark_pending(_pending())
    assert await repo.save_source_result(_src(), [_obs()]) is True
    window = await repo.load_window("u1", AT - timedelta(days=1))
    assert [s.status for s in window.sources] == ["complete"]


async def test_clear_pending_removes_only_a_pending_marker(repo):
    await repo.mark_pending(_pending())
    await repo.clear_pending("u1", AT, "msg_1", 1)
    assert await repo.get_source("u1", AT, "msg_1", 1) is None

    await repo.save_source_result(_src(status="error", count=0), [])
    await repo.clear_pending("u1", AT, "msg_1", 1)
    marker = await repo.get_source("u1", AT, "msg_1", 1)
    assert marker is not None and marker.status == "error"


async def test_requeue_flips_an_error_marker_once(repo):
    await repo.save_source_result(_src(status="error", count=0), [])
    seen = await repo.get_source("u1", AT, "msg_1", 1)
    assert seen is not None
    now = AT + timedelta(minutes=5)

    flipped = await repo.requeue(seen, now)
    assert flipped is not None
    assert (flipped.status, flipped.retry_count, flipped.processed_at) == (
        "pending",
        1,
        now,
    )
    # A second caller holding the same (now outdated) view loses.
    assert await repo.requeue(seen, now) is None
    stored = await repo.get_source("u1", AT, "msg_1", 1)
    assert stored is not None and stored.retry_count == 1


async def test_restore_reverts_a_requeue_that_could_not_be_sent(repo):
    await repo.save_source_result(_src(status="error", count=0), [])
    seen = await repo.get_source("u1", AT, "msg_1", 1)
    assert seen is not None
    flipped = await repo.requeue(seen, AT + timedelta(minutes=5))
    assert flipped is not None

    assert await repo.restore(seen, flipped) is True
    stored = await repo.get_source("u1", AT, "msg_1", 1)
    assert stored is not None
    assert (stored.status, stored.retry_count) == ("error", 1)  # attempt counted


async def test_requeue_slot_is_rate_limited_per_user(repo):
    t0 = AT + timedelta(hours=1)
    interval = timedelta(seconds=60)
    assert await repo.claim_requeue_slot("u1", t0, interval) is True
    assert (
        await repo.claim_requeue_slot("u1", t0 + timedelta(seconds=30), interval)
        is False
    )
    assert await repo.claim_requeue_slot("u2", t0, interval) is True
    assert (
        await repo.claim_requeue_slot("u1", t0 + timedelta(seconds=61), interval)
        is True
    )


async def test_requeue_slot_row_is_not_a_source_or_observation(repo):
    await repo.claim_requeue_slot("u1", AT, timedelta(seconds=60))
    window = await repo.load_window("u1", AT - timedelta(days=1))
    assert window.sources == () and window.observations == ()


async def test_erase_user_removes_pending_and_requeue_rows(repo, table):
    await repo.mark_pending(_pending())
    await repo.claim_requeue_slot("u1", AT, timedelta(seconds=60))
    await repo.erase_user("u1")
    from src.app.models.pattern_observation import ERASED_SK

    assert [k for k in table._items if k[0] == "u1"] == [("u1", ERASED_SK)]
