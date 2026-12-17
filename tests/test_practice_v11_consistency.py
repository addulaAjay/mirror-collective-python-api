"""rr-1.1 practice: read-after-write safety, bounded history, input edges.

Pins the B7 architect follow-ups:
* every practice-record read is strongly consistent (DynamoDB defaults to
  eventually consistent reads, which the moto/fake tables never show);
* a lost conditional put whose re-read still misses returns a retryable
  ``write_in_progress`` 409 with Retry-After, never a bare ``conflict``;
* completions are also written as time-ordered ``cmt#`` rows and the
  cooldown/ranking read is bounded by ``history_days``;
* logs never carry the loop family (§14);
* route inputs: whitespace-only event id, oversized path id, echo_map.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import pytest

from src.app.models.practice_record import (
    Completion,
    PracticePayload,
    Recommendation,
    completion_id_for,
    recommendation_id_for,
    sortable_ts,
)
from src.app.repositories.practice_record_repo import PracticeRecordRepo
from src.app.services.patterns.practice_config import (
    PracticeConfig,
    load_practice_config,
)
from src.app.services.patterns.practice_service import (
    WRITE_IN_PROGRESS,
    CompleteInput,
    PracticeError,
    PracticeService,
)
from tests._fakes.fake_dynamodb import FakeAioSession, FakeTable
from tests.test_practice_routes import (  # noqa: F401  (pytest fixtures)
    RECORDS,
    _complete,
    _feedback,
    _recommend,
    _rows,
    _seed,
    _snapshot,
    client,
    env,
)

T0 = datetime(2026, 9, 28, 12, 0, 0, tzinfo=timezone.utc)
USER = "u1"


# ── strongly consistent reads ────────────────────────────────────────────────


class _SpyTable(FakeTable):
    def __init__(self) -> None:
        super().__init__(primary_key=["user_id", "sk"])
        self.read_kwargs: List[Dict[str, Any]] = []

    async def get_item(self, **kwargs: Any) -> Dict[str, Any]:
        self.read_kwargs.append(kwargs)
        return await super().get_item(**kwargs)

    async def query(self, **kwargs: Any) -> Dict[str, Any]:
        self.read_kwargs.append(kwargs)
        return await super().query(**kwargs)


def test_every_repo_read_is_consistent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DYNAMODB_PRACTICE_RECORDS_TABLE", "t")
    table = _SpyTable()
    repo = PracticeRecordRepo(session=FakeAioSession({"t": table}))

    async def run() -> None:
        await repo.get_recommendation(USER, "rec_x", T0)
        await repo.get_completion(USER, "cmp_x")
        await repo.list_completions(USER, since=T0 - timedelta(days=1), until=T0)

    asyncio.run(run())
    assert len(table.read_kwargs) == 3
    assert all(k.get("ConsistentRead") is True for k in table.read_kwargs)


# ── lost conditional put → replay or retryable 409 ───────────────────────────


def _rec(rec_id: str = "rec_1") -> Recommendation:
    return Recommendation(
        user_id=USER,
        recommendation_id=rec_id,
        snapshot_id="snap_1",
        loop_family="grief",
        trend_state="rising",
        source_screen="mirror_moment",
        pool="G1",
        config_version="rr-1.1",
        practice=PracticePayload("breath_4_6", "t", "breath", 90, ("a",)),
        created_at=T0,
    )


def _cmp_input(event_id: str = "evt") -> CompleteInput:
    return CompleteInput(
        completion_event_id=event_id,
        recommendation_id="rec_1",
        snapshot_id="snap_1",
        practice_id="breath_4_6",
        source_screen="mirror_moment",
        helpful=None,
    )


class _RacingRepo:
    """A stale first read, then the conditional put loses to the twin
    request; ``winner`` is what the (consistent) re-read returns."""

    def __init__(self, winner: Optional[Completion]) -> None:
        self.winner = winner
        self.completion_reads = 0
        self.indexed: List[Completion] = []

    async def get_recommendation(self, user_id, rec_id, now):  # noqa: ANN001
        return _rec()

    async def get_completion(self, user_id, cmp_id):  # noqa: ANN001
        self.completion_reads += 1
        return None if self.completion_reads == 1 else self.winner

    async def create_completion(self, completion):  # noqa: ANN001
        return False

    async def put_completion_index(self, completion):  # noqa: ANN001
        self.indexed.append(completion)


def _service(records: Any) -> PracticeService:
    return PracticeService(records, snapshots=None, prefs=None)  # type: ignore[arg-type]


def test_complete_race_recovers_through_replay() -> None:
    winner = Completion(
        user_id=USER,
        completion_id=completion_id_for(USER, "evt"),
        completion_event_id="evt",
        recommendation_id="rec_1",
        snapshot_id="snap_1",
        practice_id="breath_4_6",
        loop_family="grief",
        trend_state="rising",
        source_screen="mirror_moment",
        config_version="rr-1.1",
        helpful=None,
        completed_at=T0 - timedelta(milliseconds=5),
    )
    repo = _RacingRepo(winner)
    result = asyncio.run(_service(repo).complete(USER, _cmp_input(), T0))
    assert result.created is False
    assert result.completion == winner
    assert repo.indexed == [winner]


def test_complete_race_with_no_row_is_retryable() -> None:
    repo = _RacingRepo(None)
    with pytest.raises(PracticeError) as info:
        asyncio.run(_service(repo).complete(USER, _cmp_input(), T0))
    assert info.value.code == WRITE_IN_PROGRESS
    assert info.value.status_code == 409
    assert info.value.next_eligible_at == T0 + timedelta(seconds=1)


def test_recommend_race_with_no_row_is_retryable(client, env) -> None:  # noqa: F811
    snap = _seed(env, "section6_rising_high")
    records = env["service"].records

    async def lost(rec, ttl):  # noqa: ANN001
        return False

    records.create_recommendation = lost  # type: ignore[method-assign]
    r = _recommend(client, snap, "overwhelm")
    assert r.status_code == 409
    assert r.json()["error"] == WRITE_IN_PROGRESS
    assert r.headers["Retry-After"] == "1"


def test_recommend_race_recovers_through_replay(client, env) -> None:  # noqa: F811
    snap = _seed(env, "section6_rising_high")
    first = _recommend(client, snap, "overwhelm", key="k").json()
    records = env["service"].records
    real_get = records.get_recommendation
    calls = {"n": 0}

    async def stale_once(user_id, rec_id, now):  # noqa: ANN001
        calls["n"] += 1
        if calls["n"] == 1:
            return None  # the twin's row is not visible yet
        return await real_get(user_id, rec_id, now)

    records.get_recommendation = stale_once  # type: ignore[method-assign]
    second = _recommend(client, snap, "overwhelm", key="k")
    assert second.status_code == 200
    assert second.json() == first
    assert first["recommendation_id"] == recommendation_id_for(env["user"].id, "k")


# ── time-ordered completion rows ─────────────────────────────────────────────


def test_completion_writes_time_ordered_row_and_vote_updates_it(
    client, env  # noqa: F811
):
    snap = _seed(env, "section6_rising_high")
    rec = _recommend(client, snap, "overwhelm").json()
    done = _complete(client, rec, helpful=True).json()
    (row,) = _rows(env, "cmt#")
    assert row["sk"] == (
        "cmt#" + sortable_ts(env["clock"].now) + "#" + done["completion_id"]
    )
    assert row["helpful"] is True
    _feedback(client, done["completion_id"], False)
    (row,) = _rows(env, "cmt#")
    assert row["helpful"] is False
    assert len(_rows(env, "cmp#")) == 1


def test_replay_heals_a_missing_time_ordered_row(client, env):  # noqa: F811
    snap = _seed(env, "section6_rising_high")
    rec = _recommend(client, snap, "overwhelm").json()
    _complete(client, rec)
    table = env["tables"][RECORDS]
    for row in _rows(env, "cmt#"):  # crash between the two writes
        asyncio.run(table.delete_item(Key={"user_id": row["user_id"], "sk": row["sk"]}))
    assert _complete(client, rec).status_code == 200
    assert len(_rows(env, "cmt#")) == 1
    # And ranking sees it again: the recent-use penalty rotates the practice.
    r = _recommend(client, _snapshot(env), "overwhelm", key="k2")
    assert r.status_code == 200, r.text
    assert r.json()["practice"]["id"] != rec["practice"]["id"]


def test_list_completions_is_bounded_by_window(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DYNAMODB_PRACTICE_RECORDS_TABLE", "t")
    repo = PracticeRecordRepo(session=FakeAioSession({"t": _SpyTable()}))
    base = Completion(
        user_id=USER,
        completion_id="cmp_a",
        completion_event_id="a",
        recommendation_id="rec_1",
        snapshot_id="snap_1",
        practice_id="breath_4_6",
        loop_family="grief",
        trend_state=None,
        source_screen="mirror_moment",
        config_version="rr-1.1",
        helpful=None,
        completed_at=T0 - timedelta(days=181),
    )
    inside = replace(base, completion_id="cmp_b", completed_at=T0)
    edge = replace(base, completion_id="cmp_c", completed_at=T0 - timedelta(days=180))

    async def run() -> List[str]:
        for c in (base, inside, edge):
            await repo.put_completion_index(c)
        got = await repo.list_completions(
            USER, since=T0 - timedelta(days=180), until=T0
        )
        return sorted(c.completion_id for c in got)

    assert asyncio.run(run()) == ["cmp_b", "cmp_c"]


def test_sortable_ts_orders_like_time() -> None:
    a = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    b = a + timedelta(microseconds=500000)
    assert sortable_ts(a) == "2026-01-01T00:00:00.000000Z"
    assert sortable_ts(a) < sortable_ts(b) < sortable_ts(a + timedelta(seconds=1))


# ── config ───────────────────────────────────────────────────────────────────


def test_history_window_and_short_recommendation_ttl() -> None:
    cfg = load_practice_config()
    assert cfg.history_days == 180
    assert cfg.recommendation_ttl_days == 1


def test_history_days_must_cover_recent_use_window() -> None:
    data = load_practice_config().model_dump()
    data["history_days"] = 7  # == ranking.recent_use_days
    PracticeConfig.model_validate(data)
    data["history_days"] = 6  # < ranking.recent_use_days (7)
    with pytest.raises(ValueError, match="recent_use_days"):
        PracticeConfig.model_validate(data)


def test_family_cooldown_key_is_rejected() -> None:
    # The cooldown was removed; a stale key in the YAML must fail at load.
    data = load_practice_config().model_dump()
    data["families"]["grief"]["cooldown_hours"] = 24
    with pytest.raises(ValueError, match="cooldown_hours"):
        PracticeConfig.model_validate(data)


# ── logs ─────────────────────────────────────────────────────────────────────


def test_logs_never_carry_the_loop_family(client, env, caplog):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    snap = _seed(env, "six_families")
    rec = _recommend(client, snap, "grief").json()
    _complete(client, rec)
    practice_logs = [
        r.getMessage() for r in caplog.records if "practice" in r.name.lower()
    ]
    assert practice_logs, "expected practice service logs"
    assert all("grief" not in m for m in practice_logs)


# ── route input edges ────────────────────────────────────────────────────────


def test_whitespace_event_id_is_rejected(client, env):  # noqa: F811
    snap = _seed(env, "section6_rising_high")
    rec = _recommend(client, snap, "overwhelm").json()
    r = _complete(client, rec, event_id="   ", headers={})
    assert r.status_code == 422
    assert _rows(env, "cmp#") == []


def test_event_id_is_stripped(client, env):  # noqa: F811
    snap = _seed(env, "section6_rising_high")
    rec = _recommend(client, snap, "overwhelm").json()
    a = _complete(client, rec, event_id=" e1 ", headers={}).json()
    b = _complete(client, rec, event_id="e1").json()
    assert a == b


@pytest.mark.parametrize(
    "path",
    [
        "/api/practice/completions/{id}/feedback",
        "/api/practice/complete/{id}/helpful",
    ],
)
def test_oversized_completion_id_is_422(client, env, path):  # noqa: F811
    r = client.patch(path.format(id="x" * 201), json={"helpful": True})
    assert r.status_code == 422


def test_echo_map_source_screen_is_rejected(client, env):  # noqa: F811
    snap = _seed(env, "section6_rising_high")
    loop = next(lp for lp in snap.loops if lp.loop_family == "overwhelm")
    r = client.post(
        "/api/echo/recommend-practice",
        json={
            "snapshot_id": snap.snapshot_id,
            "loop_family": "overwhelm",
            "trend_state": loop.trend_state,
            "source_screen": "echo_map",
        },
        headers={"Idempotency-Key": "k"},
    )
    assert r.status_code == 422
