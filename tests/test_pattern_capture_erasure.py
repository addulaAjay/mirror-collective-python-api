"""Derived pattern evidence follows the user's deletions (handoff §14).

Chat has no message edit or single-message delete today. The deletion paths
that exist are account deletion (DELETE /api/auth/account) and
ConversationService.delete_conversation (not routed yet). Both remove the
derived observations and block late queued results; neither lets an erasure
failure break the user-facing deletion.
"""

from __future__ import annotations

import importlib
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.app.models.pattern_observation import ObservationRecord, SourceRecord
from src.app.repositories.pattern_observation_repo import PatternObservationRepo
from src.app.services.patterns.capture import erasure
from src.app.services.patterns.capture.message import parse_message_ts
from tests import conftest as _conftest
from tests._fakes.fake_dynamodb import FakeAioSession, FakeTable

pytestmark = pytest.mark.asyncio

TABLE = "obs-erasure-test"
TS1 = "2026-09-28T12:00:00.000000Z"
TS2 = "2026-09-28T12:05:00.000000Z"


@pytest.fixture
def repo(monkeypatch) -> PatternObservationRepo:
    monkeypatch.setenv("DYNAMODB_PATTERN_OBSERVATIONS_TABLE", TABLE)
    session = FakeAioSession({TABLE: FakeTable(primary_key=["user_id", "sk"])})
    return PatternObservationRepo(session=session)


async def _store(repo, source_id: str, ts: str, user: str = "u1") -> None:
    at = parse_message_ts(ts)
    common = dict(
        user_id=user,
        source_id=source_id,
        source_version=1,
        source_type="chat",
        observed_at=at,
    )
    await repo.save_source_result(
        SourceRecord(
            **common,
            status="complete",
            observation_count=1,
            extractor_version="rr-1.1",
            processed_at=at,
        ),
        [
            ObservationRecord(
                **common,
                loop_family="overwhelm",
                raw_level=2,
                confidence=0.9,
                evidence_start=0,
                evidence_end=5,
                extractor_version="rr-1.1",
                config_version="rr-1.1",
            )
        ],
    )


async def _active(repo, user="u1"):
    return await repo.list_active_since(user, parse_message_ts(TS1) - timedelta(days=1))


def _message(mid: str, ts: str, role: str = "user"):
    return SimpleNamespace(message_id=mid, timestamp=ts, role=role)


async def test_erase_user_evidence_removes_everything(repo):
    await _store(repo, "m1", TS1)
    assert await erasure.erase_user_evidence("u1", repo_factory=lambda: repo) is True
    assert await _active(repo) == []
    assert await repo.is_user_erased("u1") is True


async def test_erase_user_evidence_failure_is_logged_not_raised(caplog):
    broken = MagicMock()
    broken.erase_user = AsyncMock(side_effect=RuntimeError("ddb down"))
    ok = await erasure.erase_user_evidence("u1", repo_factory=lambda: broken)
    assert ok is False
    assert "u1" in caplog.text and "pattern evidence erasure failed" in caplog.text


async def test_erase_conversation_evidence_removes_only_its_user_turns(repo):
    await _store(repo, "m1", TS1)
    await _store(repo, "m2", TS2)
    await _store(repo, "other", TS2, user="u2")

    ok = await erasure.erase_conversation_evidence(
        "u1",
        [_message("m1", TS1), _message("a1", TS1, role="assistant")],
        repo_factory=lambda: repo,
    )

    assert ok is True
    assert [r.source_id for r in await _active(repo)] == ["m2"]
    assert len(await _active(repo, "u2")) == 1
    # A queued result for the deleted turn can't come back.
    await _store(repo, "m1", TS1)
    assert [r.source_id for r in await _active(repo)] == ["m2"]


async def test_erase_conversation_evidence_failure_is_logged_not_raised(caplog):
    broken = MagicMock()
    broken.delete_source = AsyncMock(side_effect=RuntimeError("ddb down"))
    ok = await erasure.erase_conversation_evidence(
        "u1", [_message("m1", TS1)], repo_factory=lambda: broken
    )
    assert ok is False
    assert "pattern evidence erasure failed" in caplog.text


# ── wiring into the existing deletion paths ──────────────────────────────


async def test_account_deletion_erases_pattern_evidence(monkeypatch):
    from src.app.controllers import auth_controller as module

    calls = []

    async def fake_erase(user_id, **_kw):
        calls.append(user_id)
        return False  # even a failed erasure must not fail the deletion

    monkeypatch.setattr(module, "erase_user_evidence", fake_erase)
    controller = module.AuthController.__new__(module.AuthController)
    controller.cognito_service = MagicMock(admin_delete_user=AsyncMock())
    controller.user_service = MagicMock(
        get_user_profile=AsyncMock(return_value=MagicMock(email="p@example.com")),
        delete_user_account=AsyncMock(),
    )

    result = await controller.delete_account({"id": "user-1", "email": "p@e.com"})

    assert result.success is True
    assert calls == ["user-1"]


@pytest.fixture
def conversation_module():
    """The real ConversationService module (tests/conftest patches the class)."""
    _conftest.conversation_service_patcher.stop()
    try:
        import src.app.services.conversation_service as module

        importlib.reload(module)
        yield module
    finally:
        _conftest.mock_conversation_service_class = (
            _conftest.conversation_service_patcher.start()
        )


async def test_conversation_deletion_erases_its_turns(conversation_module, monkeypatch):
    erased = []

    async def fake_erase(user_id, messages, **_kw):
        erased.append((user_id, [m.message_id for m in messages]))
        return True

    monkeypatch.setattr(conversation_module, "erase_conversation_evidence", fake_erase)
    service = conversation_module.ConversationService.__new__(
        conversation_module.ConversationService
    )
    ddb = MagicMock()
    ddb.get_conversation_messages = AsyncMock(
        side_effect=[
            ([_message("m1", TS1)], {"k": 1}),
            ([_message("m2", TS2)], None),
        ]
    )
    ddb.delete_conversation = AsyncMock(return_value=True)
    service.dynamodb_service = ddb
    service.get_conversation = AsyncMock(return_value=MagicMock())

    assert await service.delete_conversation("c1", "u1") is True
    assert erased == [("u1", ["m1", "m2"])]


# ── the published snapshot follows the deletion (M1) ──────────────────────

SNAP_TABLE = "snap-erasure-test"


@pytest.fixture
def snapshots(monkeypatch):
    from src.app.repositories.pattern_snapshot_repo import PatternSnapshotRepo

    monkeypatch.setenv("DYNAMODB_PATTERN_SNAPSHOTS_TABLE", SNAP_TABLE)
    session = FakeAioSession({SNAP_TABLE: FakeTable(primary_key=["user_id", "sk"])})
    return PatternSnapshotRepo(session=session)


async def test_conversation_deletion_invalidates_the_published_snapshot(
    repo, snapshots
):
    from src.app.services.patterns.snapshot_service import PatternSnapshotService

    now = parse_message_ts(TS2) + timedelta(minutes=1)
    await _store(repo, "m1", TS1)
    svc = PatternSnapshotService(repo, snapshots=snapshots)
    before = await svc.current("u1", now=now)
    assert [lp.loop_family for lp in before.loops] == ["overwhelm"]
    assert await snapshots.get_current("u1") is not None

    ok = await erasure.erase_conversation_evidence(
        "u1",
        [_message("m1", TS1)],
        repo_factory=lambda: repo,
        snapshots_factory=lambda: snapshots,
    )

    assert ok is True
    # Pointer-only readers (chat preflight) stop seeing the deleted patterns
    # at once, without waiting for a GET /echo/snapshot.
    assert await snapshots.get_current("u1") is None
    # The next snapshot read rebuilds from what is left.
    after = await svc.current("u1", now=now)
    assert after.loops == [] and after.snapshot_id != before.snapshot_id
    assert (await snapshots.get_current("u1")).snapshot.snapshot_id == after.snapshot_id


async def test_account_erasure_invalidates_the_published_snapshot(repo, snapshots):
    from src.app.services.patterns.snapshot_service import PatternSnapshotService

    await _store(repo, "m1", TS1)
    now = parse_message_ts(TS1) + timedelta(minutes=1)
    await PatternSnapshotService(repo, snapshots=snapshots).current("u1", now=now)

    ok = await erasure.erase_user_evidence(
        "u1", repo_factory=lambda: repo, snapshots_factory=lambda: snapshots
    )

    assert ok is True
    assert await snapshots.get_current("u1") is None


async def test_snapshot_invalidation_is_attempted_even_if_evidence_erasure_fails(
    snapshots, caplog
):
    from src.app.repositories.pattern_snapshot_repo import PublishedSnapshot
    from src.app.services.patterns.contract import SnapshotV11

    snap = SnapshotV11(
        snapshot_id="snap_a",
        config_version="rr-1.1",
        generated_at=parse_message_ts(TS1),
        observed_through=None,
        status="insufficient_evidence",
        analysis_status="complete",
        motif_session=None,
        loops=[],
    )
    await snapshots.publish(
        "u1",
        PublishedSnapshot(
            snapshot=snap, content_hash="h", version=1, previous_snapshot_id=None
        ),
        expected_version=None,
    )
    broken = MagicMock()
    broken.delete_source = AsyncMock(side_effect=RuntimeError("ddb down"))

    ok = await erasure.erase_conversation_evidence(
        "u1",
        [_message("m1", TS1)],
        repo_factory=lambda: broken,
        snapshots_factory=lambda: snapshots,
    )

    assert ok is False
    assert await snapshots.get_current("u1") is None


async def test_snapshot_invalidation_failure_is_logged_not_raised(repo, caplog):
    await _store(repo, "m1", TS1)
    broken = MagicMock()
    broken.invalidate = AsyncMock(side_effect=RuntimeError("ddb down"))

    ok = await erasure.erase_conversation_evidence(
        "u1",
        [_message("m1", TS1)],
        repo_factory=lambda: repo,
        snapshots_factory=lambda: broken,
    )

    assert ok is False
    assert "pattern snapshot invalidation failed" in caplog.text
