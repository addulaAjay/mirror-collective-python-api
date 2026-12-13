"""Account deletion erases every Reflection Room record (handoff §14).

End to end over in-memory tables: DELETE /api/auth/account's controller
marks the account erased and queues a job; the job's handler deletes the
user's rows from every table, including published snapshots; a partial
failure is retried by SQS until it completes; nothing is readable once the
marker is written.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.app.jobs import account_erasure_job
from src.app.repositories.reflection_session_repo import GSI_USER_CREATED
from src.app.services import account_erasure
from src.app.services.account_erasure import (
    ERASURE_FAILED_LOG,
    AccountErasureRequester,
    ErasureIncomplete,
    ErasureMessage,
    ErasureStep,
    InvalidErasureMessage,
    default_steps,
    erase_reflection_room,
)
from tests._fakes.fake_dynamodb import FakeAioSession, FakeTable

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)

TABLES: Dict[str, Dict[str, Any]] = {
    "DYNAMODB_PATTERN_OBSERVATIONS_TABLE": {"pk": ["user_id", "sk"]},
    "DYNAMODB_PATTERN_SNAPSHOTS_TABLE": {"pk": ["user_id", "sk"]},
    "DYNAMODB_PRACTICE_RECORDS_TABLE": {"pk": ["user_id", "sk"]},
    "DYNAMODB_PRACTICE_COMPLETIONS_TABLE": {"pk": ["user_id", "completion_id"]},
    "DYNAMODB_USER_PERSONALIZATION_TABLE": {"pk": ["user_id"]},
    "DYNAMODB_ECHO_LOOP_STATE_TABLE": {"pk": ["user_id", "loop_id"]},
    "DYNAMODB_REFLECTION_SESSIONS_TABLE": {
        "pk": ["session_id"],
        "indexes": {GSI_USER_CREATED: ["user_id", "created_at"]},
    },
    # Mirror Pledge votes: keyed by cycle, so erasure walks every cycle id.
    "DYNAMODB_PLEDGE_VOTES_TABLE": {"pk": ["cycle_id", "user_id"]},
}

# Not user data; read by the pledge_votes step for the cycle ids. Includes a
# test- cycle, which erasure must cover too.
PLEDGE_CYCLES_ENV = "DYNAMODB_PLEDGE_CYCLES_TABLE"
PLEDGE_CYCLE_IDS = ("2027-Q1", "2027-Q2", "test-smoke")


def _rows(user: str) -> Dict[str, List[Dict[str, Any]]]:
    return {
        "DYNAMODB_PATTERN_OBSERVATIONS_TABLE": [
            {"user_id": user, "sk": "src#2026-12-01#m1#v1#obs#overwhelm"},
            {"user_id": user, "sk": "src#2026-12-01#m1#v1#source"},
        ],
        # A published snapshot: the pointer and its history row.
        "DYNAMODB_PATTERN_SNAPSHOTS_TABLE": [
            {"user_id": user, "sk": "current", "payload": "{}"},
            {"user_id": user, "sk": "snap#snap_a", "payload": "{}"},
        ],
        "DYNAMODB_PRACTICE_RECORDS_TABLE": [
            {"user_id": user, "sk": "rec#r1"},
            {"user_id": user, "sk": "cmp#c1"},
            {"user_id": user, "sk": "cmt#2026-12-01#c1"},
        ],
        "DYNAMODB_PRACTICE_COMPLETIONS_TABLE": [
            {"user_id": user, "completion_id": "2026-12-01T00:00:00Z#c1"},
        ],
        "DYNAMODB_USER_PERSONALIZATION_TABLE": [{"user_id": user, "flags": {}}],
        "DYNAMODB_ECHO_LOOP_STATE_TABLE": [{"user_id": user, "loop_id": "burst"}],
        "DYNAMODB_REFLECTION_SESSIONS_TABLE": [
            {"session_id": f"{user}-s1", "user_id": user, "created_at": "2026-12-01"}
        ],
        "DYNAMODB_PLEDGE_VOTES_TABLE": [
            {"cycle_id": c, "user_id": user, "cause_id": "mental-health"}
            for c in PLEDGE_CYCLE_IDS
        ],
    }


@pytest.fixture
async def tables(monkeypatch) -> Dict[str, FakeTable]:
    """Every Reflection Room table, seeded for u1 (deleted) and u2 (kept)."""
    built: Dict[str, FakeTable] = {}
    for env, spec in TABLES.items():
        monkeypatch.setenv(env, env.lower())
        built[env] = FakeTable(spec["pk"], indexes=spec.get("indexes"), page_size=2)
    for user in ("u1", "u2"):
        for env, rows in _rows(user).items():
            for row in rows:
                await built[env].put_item(Item=row)
    monkeypatch.setenv(PLEDGE_CYCLES_ENV, PLEDGE_CYCLES_ENV.lower())
    cycles = FakeTable(["cycle_id"])
    for cycle_id in PLEDGE_CYCLE_IDS:
        await cycles.put_item(Item={"cycle_id": cycle_id})
    session = FakeAioSession(
        {
            **{env.lower(): t for env, t in built.items()},
            PLEDGE_CYCLES_ENV.lower(): cycles,
        }
    )
    monkeypatch.setattr("aioboto3.Session", lambda *a, **k: session)
    return built


def _owned(table: FakeTable, user: str) -> List[Dict[str, Any]]:
    return [i for i in table._all_items() if i.get("user_id") == user]


def _sqs_event(*bodies: str) -> Dict[str, Any]:
    return {
        "Records": [{"messageId": f"msg-{i}", "body": b} for i, b in enumerate(bodies)]
    }


def _assert_u1_gone_u2_kept(tables: Dict[str, FakeTable]) -> None:
    for env, table in tables.items():
        left = [
            i
            for i in _owned(table, "u1")
            if not (
                env == "DYNAMODB_PATTERN_OBSERVATIONS_TABLE" and i["sk"] == "~erased"
            )
        ]
        assert left == [], f"{env} still holds u1 rows: {left}"
        assert len(_owned(table, "u2")) == len(_rows("u2")[env]), env


class _Queue:
    def __init__(self) -> None:
        self.bodies: List[str] = []

    async def __call__(self, body: str) -> None:
        self.bodies.append(body)


def _controller(module: Any) -> Any:
    controller = module.AuthController.__new__(module.AuthController)
    controller.cognito_service = MagicMock(
        admin_delete_user=AsyncMock(),
        find_username_by_sub=AsyncMock(return_value="p@example.com"),
    )
    controller.user_service = MagicMock(
        get_user_profile=AsyncMock(return_value=MagicMock(email="p@example.com")),
        delete_user_account=AsyncMock(),
    )
    return controller


# ── account deletion, end to end ─────────────────────────────────────────


async def test_account_deletion_erases_every_table_including_snapshots(
    tables, monkeypatch
):
    from src.app.controllers import auth_controller as module
    from src.app.repositories.pattern_observation_repo import PatternObservationRepo

    queue = _Queue()
    requester = AccountErasureRequester(
        marker=PatternObservationRepo(), send=queue, now=lambda: NOW
    )
    monkeypatch.setattr(module, "get_account_erasure_requester", lambda: requester)

    result = await _controller(module).delete_account(
        {"id": "u1", "email": "p@example.com"}
    )

    assert result.success is True
    # On the request path only the marker is written: the bulk delete is a job.
    assert await PatternObservationRepo().is_user_erased("u1") is True
    assert len(_owned(tables["DYNAMODB_PATTERN_SNAPSHOTS_TABLE"], "u1")) == 2
    assert [json.loads(b)["user_id"] for b in queue.bodies] == ["u1"]

    response = await account_erasure_job.handle_records(
        _sqs_event(*queue.bodies)["Records"], run=erase_reflection_room
    )

    assert response == {"batchItemFailures": []}
    _assert_u1_gone_u2_kept(tables)


async def test_account_deletion_erases_published_snapshots(tables):
    await erase_reflection_room("u1")

    assert _owned(tables["DYNAMODB_PATTERN_SNAPSHOTS_TABLE"], "u1") == []
    assert len(_owned(tables["DYNAMODB_PATTERN_SNAPSHOTS_TABLE"], "u2")) == 2


async def test_default_steps_cover_every_reflection_room_table():
    names = [s.name for s in default_steps()]
    assert names[0] == "pattern_observations"  # writes the marker first
    assert set(names) == {
        "pattern_observations",
        "pattern_snapshots",
        "practice_records",
        "practice_completions",
        "user_personalization",
        "echo_loop_state",
        "reflection_sessions",
        "pledge_votes",
    }


async def test_pledge_votes_are_erased_in_every_cycle(tables):
    removed = await erase_reflection_room("u1")

    assert removed["pledge_votes"] == len(PLEDGE_CYCLE_IDS)
    votes = tables["DYNAMODB_PLEDGE_VOTES_TABLE"]
    assert _owned(votes, "u1") == []
    assert len(_owned(votes, "u2")) == len(PLEDGE_CYCLE_IDS)


async def test_erasure_is_idempotent(tables):
    await erase_reflection_room("u1")
    removed = await erase_reflection_room("u1")
    assert set(removed.values()) == {0}
    _assert_u1_gone_u2_kept(tables)


# ── partial failure is retried ───────────────────────────────────────────


async def test_partial_failure_runs_the_other_steps_then_raises(caplog):
    done: List[str] = []

    async def ok(name: str, user_id: str) -> int:
        done.append(name)
        return 1

    async def boom(user_id: str) -> int:
        raise RuntimeError("throttled")

    steps = [
        ErasureStep("a", lambda u: ok("a", u)),
        ErasureStep("b", boom),
        ErasureStep("c", lambda u: ok("c", u)),
    ]
    with caplog.at_level(logging.ERROR), pytest.raises(ErasureIncomplete) as err:
        await erase_reflection_room("u1", steps)

    assert done == ["a", "c"]
    assert err.value.failed == ("b",)
    assert ERASURE_FAILED_LOG in caplog.text and "u1" in caplog.text
    assert "throttled" not in caplog.text  # type only, never the message


async def test_partial_failure_is_retried_until_complete(tables, monkeypatch):
    from src.app.repositories.pattern_snapshot_repo import PatternSnapshotRepo

    real = PatternSnapshotRepo.delete_for_user
    calls = {"n": 0}

    async def flaky(self, user_id: str) -> int:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("ProvisionedThroughputExceeded")
        return await real(self, user_id)

    monkeypatch.setattr(PatternSnapshotRepo, "delete_for_user", flaky)
    body = ErasureMessage.for_user("u1", NOW).to_body()

    first = await account_erasure_job.handle_records(
        _sqs_event(body)["Records"], run=erase_reflection_room
    )
    # Reported as failed so SQS redelivers it; the other tables are done.
    assert first == {"batchItemFailures": [{"itemIdentifier": "msg-0"}]}
    assert len(_owned(tables["DYNAMODB_PATTERN_SNAPSHOTS_TABLE"], "u1")) == 2
    assert _owned(tables["DYNAMODB_PRACTICE_RECORDS_TABLE"], "u1") == []

    second = await account_erasure_job.handle_records(
        _sqs_event(body)["Records"], run=erase_reflection_room
    )
    assert second == {"batchItemFailures": []}
    _assert_u1_gone_u2_kept(tables)


async def test_job_acknowledges_a_poison_message_and_logs_it(caplog):
    run = AsyncMock()
    with caplog.at_level(logging.ERROR):
        out = await account_erasure_job.handle_records(
            _sqs_event("not json", json.dumps({"type": "x"}))["Records"], run=run
        )
    assert out == {"batchItemFailures": []}
    run.assert_not_awaited()
    assert caplog.text.count(ERASURE_FAILED_LOG) == 2


async def test_job_reports_unexpected_errors_for_retry():
    run = AsyncMock(side_effect=RuntimeError("bug"))
    body = ErasureMessage.for_user("u1", NOW).to_body()
    out = await account_erasure_job.handle_records(_sqs_event(body)["Records"], run=run)
    assert out == {"batchItemFailures": [{"itemIdentifier": "msg-0"}]}


# ── request path ─────────────────────────────────────────────────────────


async def test_request_marks_then_queues():
    order: List[str] = []
    marker = MagicMock(mark_erased=AsyncMock(side_effect=lambda u: order.append("m")))

    async def send(body: str) -> None:
        order.append("s")

    inline = AsyncMock()
    requester = AccountErasureRequester(
        marker=marker, send=send, run_inline=inline, now=lambda: NOW
    )

    assert await requester.request("u1") is True
    assert order == ["m", "s"]
    inline.assert_not_awaited()


async def test_queue_failure_falls_back_to_inline_erasure(caplog):
    marker = MagicMock(mark_erased=AsyncMock())
    inline = AsyncMock(return_value={})
    requester = AccountErasureRequester(
        marker=marker,
        send=AsyncMock(side_effect=RuntimeError("sqs down")),
        run_inline=inline,
        now=lambda: NOW,
    )

    with caplog.at_level(logging.ERROR):
        assert await requester.request("u1") is True
    inline.assert_awaited_once_with("u1")
    assert ERASURE_FAILED_LOG not in caplog.text  # recovered, no alarm


async def test_queue_and_inline_failure_is_alarmed_not_raised(caplog):
    requester = AccountErasureRequester(
        marker=MagicMock(mark_erased=AsyncMock()),
        send=AsyncMock(side_effect=RuntimeError("sqs down")),
        run_inline=AsyncMock(side_effect=ErasureIncomplete(["pattern_snapshots"])),
        now=lambda: NOW,
    )
    with caplog.at_level(logging.ERROR):
        assert await requester.request("u1") is False
    assert ERASURE_FAILED_LOG in caplog.text and "u1" in caplog.text


async def test_marker_failure_is_alarmed_and_the_job_still_queued(caplog):
    queue = _Queue()
    requester = AccountErasureRequester(
        marker=MagicMock(mark_erased=AsyncMock(side_effect=RuntimeError("ddb"))),
        send=queue,
        now=lambda: NOW,
    )
    with caplog.at_level(logging.ERROR):
        assert await requester.request("u1") is True
    assert len(queue.bodies) == 1
    assert ERASURE_FAILED_LOG in caplog.text


async def test_account_deletion_never_fails_because_of_erasure(monkeypatch):
    from src.app.controllers import auth_controller as module

    requester = MagicMock(request=AsyncMock(return_value=False))
    monkeypatch.setattr(module, "get_account_erasure_requester", lambda: requester)

    result = await _controller(module).delete_account({"id": "u1", "email": "a@b.c"})

    assert result.success is True
    requester.request.assert_awaited_once_with("u1")


# ── message ──────────────────────────────────────────────────────────────


def test_message_round_trips_ids_only():
    body = ErasureMessage.for_user("u1", NOW).to_body()
    assert set(json.loads(body)) == {"type", "user_id", "requested_at"}
    assert ErasureMessage.from_body(body).user_id == "u1"


@pytest.mark.parametrize("user_id", ["", "  ", " u1", "x" * 129, None])
def test_message_rejects_bad_user_ids(user_id):
    body = json.dumps({"type": "account_erasure", "user_id": user_id})
    with pytest.raises(InvalidErasureMessage):
        ErasureMessage.from_body(body)


def test_requester_uses_the_registered_queue(monkeypatch):
    monkeypatch.setenv("SERVICE_NAME", "svc")
    monkeypatch.setenv("STAGE", "production-v2")
    monkeypatch.delenv("SQS_ACCOUNT_ERASURE_QUEUE", raising=False)
    account_erasure.get_account_erasure_requester.cache_clear()
    try:
        requester = account_erasure.get_account_erasure_requester()
        sender = getattr(requester, "_send")
        assert sender._queue_name == "svc-account-erasure-production-v2"
    finally:
        account_erasure.get_account_erasure_requester.cache_clear()
