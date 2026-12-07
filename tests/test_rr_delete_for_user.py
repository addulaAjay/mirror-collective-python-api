"""Every Reflection Room repo can remove all of one user's rows (handoff §14).

Account deletion calls ``delete_for_user`` on each repo (see
services/account_erasure.py). Each one must:
  * remove every row the user owns, across query pages;
  * leave other users' rows alone;
  * be idempotent (a retry after a partial run removes the rest, then 0);
  * read the base table strongly consistently, so a row written just before
    the erasure is not missed (a GSI cannot be read consistently).
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List

import pytest

from src.app.repositories.echo_loop_state_repo import EchoLoopStateRepo
from src.app.repositories.pattern_observation_repo import PatternObservationRepo
from src.app.repositories.pattern_snapshot_repo import PatternSnapshotRepo
from src.app.repositories.practice_completion_repo import PracticeCompletionRepo
from src.app.repositories.practice_record_repo import PracticeRecordRepo
from src.app.repositories.reflection_session_repo import (
    GSI_USER_CREATED,
    ReflectionSessionRepo,
)
from src.app.repositories.user_personalization_repo import UserPersonalizationRepo
from tests._fakes.fake_dynamodb import FakeAioSession, FakeTable

pytestmark = pytest.mark.asyncio

ROWS = 7  # more than one page at PAGE_SIZE
PAGE_SIZE = 3


class Case:
    def __init__(
        self,
        env: str,
        repo_cls: Callable[..., Any],
        primary_key: List[str],
        make_row: Callable[[str, int], Dict[str, Any]],
        rows: int = ROWS,
        indexes: Dict[str, List[str]] | None = None,
        consistent: bool = True,
    ):
        self.env = env
        self.repo_cls = repo_cls
        self.primary_key = primary_key
        self.make_row = make_row
        self.rows = rows
        self.indexes = indexes
        self.consistent = consistent

    def __repr__(self) -> str:
        return self.repo_cls.__name__


CASES = [
    Case(
        "DYNAMODB_PATTERN_SNAPSHOTS_TABLE",
        PatternSnapshotRepo,
        ["user_id", "sk"],
        lambda u, i: {
            "user_id": u,
            "sk": "current" if i == 0 else f"snap#s{i}",
            "payload": "{}",
        },
    ),
    Case(
        "DYNAMODB_PRACTICE_RECORDS_TABLE",
        PracticeRecordRepo,
        ["user_id", "sk"],
        lambda u, i: {"user_id": u, "sk": ["rec#", "cmp#", "cmt#"][i % 3] + str(i)},
    ),
    Case(
        "DYNAMODB_PRACTICE_COMPLETIONS_TABLE",
        PracticeCompletionRepo,
        ["user_id", "completion_id"],
        lambda u, i: {"user_id": u, "completion_id": f"2026-01-0{i}T00:00:00Z#{i}"},
    ),
    Case(
        "DYNAMODB_ECHO_LOOP_STATE_TABLE",
        EchoLoopStateRepo,
        ["user_id", "loop_id"],
        lambda u, i: {"user_id": u, "loop_id": f"loop{i}"},
    ),
    Case(
        "DYNAMODB_USER_PERSONALIZATION_TABLE",
        UserPersonalizationRepo,
        ["user_id"],
        lambda u, i: {"user_id": u, "flags": {}},
        rows=1,
    ),
    Case(
        "DYNAMODB_REFLECTION_SESSIONS_TABLE",
        ReflectionSessionRepo,
        ["session_id"],
        lambda u, i: {
            "session_id": f"{u}-sess{i}",
            "user_id": u,
            "created_at": f"2026-01-0{i}T00:00:00Z",
        },
        indexes={GSI_USER_CREATED: ["user_id", "created_at"]},
        consistent=False,
    ),
]


async def _setup(case: Case, monkeypatch):
    name = f"{case.env.lower()}-test"
    monkeypatch.setenv(case.env, name)
    table = FakeTable(case.primary_key, indexes=case.indexes, page_size=PAGE_SIZE)
    for user in ("u1", "u2"):
        for i in range(case.rows):
            await table.put_item(Item=case.make_row(user, i))
    repo = case.repo_cls(session=FakeAioSession({name: table}))
    return repo, table


def _owned(table: FakeTable, user: str) -> List[Dict[str, Any]]:
    return [i for i in table._all_items() if i.get("user_id") == user]


@pytest.mark.parametrize("case", CASES, ids=repr)
async def test_delete_for_user_removes_every_row_of_that_user_only(
    case: Case, monkeypatch
):
    repo, table = await _setup(case, monkeypatch)

    removed = await repo.delete_for_user("u1")

    assert removed == case.rows
    assert _owned(table, "u1") == []
    assert len(_owned(table, "u2")) == case.rows


@pytest.mark.parametrize("case", CASES, ids=repr)
async def test_delete_for_user_is_idempotent(case: Case, monkeypatch):
    repo, table = await _setup(case, monkeypatch)
    await repo.delete_for_user("u1")

    assert await repo.delete_for_user("u1") == 0
    assert await repo.delete_for_user("never-existed") == 0
    assert len(_owned(table, "u2")) == case.rows


@pytest.mark.parametrize("case", CASES, ids=repr)
async def test_delete_for_user_reads_consistently_where_possible(
    case: Case, monkeypatch
):
    repo, table = await _setup(case, monkeypatch)
    await repo.delete_for_user("u1")

    queries = [kw for op, kw in table.read_calls if op == "query"]
    assert queries, "rows must be found with a paginated query, not a scan"
    if case.consistent:
        assert all(kw.get("ConsistentRead") is True for kw in queries)


async def test_observation_erase_user_pages_through_heavy_accounts(monkeypatch):
    monkeypatch.setenv("DYNAMODB_PATTERN_OBSERVATIONS_TABLE", "obs-test")
    table = FakeTable(["user_id", "sk"], page_size=PAGE_SIZE)
    for i in range(10):
        await table.put_item(Item={"user_id": "u1", "sk": f"src#{i:03d}#v1#source"})
    await table.put_item(Item={"user_id": "u2", "sk": "src#000#v1#source"})
    repo = PatternObservationRepo(session=FakeAioSession({"obs-test": table}))

    assert await repo.erase_user("u1") == 10
    assert [i["sk"] for i in _owned(table, "u1")] == ["~erased"]
    assert len(_owned(table, "u2")) == 1


async def test_mark_erased_is_idempotent_and_blocks(monkeypatch):
    monkeypatch.setenv("DYNAMODB_PATTERN_OBSERVATIONS_TABLE", "obs-test")
    table = FakeTable(["user_id", "sk"])
    repo = PatternObservationRepo(session=FakeAioSession({"obs-test": table}))

    assert await repo.is_user_erased("u1") is False
    await repo.mark_erased("u1")
    first = _owned(table, "u1")
    await repo.mark_erased("u1")

    assert await repo.is_user_erased("u1") is True
    # The first erasure time is kept.
    assert _owned(table, "u1") == first
