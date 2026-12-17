"""rr-1.1 practice routes (handoff V1.1 §11–§14, §16 acceptance).

POST /api/echo/recommend-practice, POST /api/practice/complete,
PATCH /api/practice/completions/{id}/feedback and the legacy
PATCH /api/practice/complete/{id}/helpful alias, through real repos over fake
DynamoDB and the real snapshot service.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any, Dict, Iterator, List, Optional

import pytest
from fastapi.testclient import TestClient

from scripts.generate_rr_fixtures import CASES, NOW
from src.app.api.practice_routes import (
    get_clock,
    get_legacy_completion_repo,
    get_practice_service,
    get_telemetry_emitter,
)
from src.app.core.security import get_current_user
from src.app.handler import app
from src.app.models.pattern_observation import ObservationRecord, SourceRecord
from src.app.models.practice_completion import PracticeCompletion
from src.app.repositories.pattern_observation_repo import PatternObservationRepo
from src.app.repositories.pattern_snapshot_repo import PatternSnapshotRepo
from src.app.repositories.practice_completion_repo import PracticeCompletionRepo
from src.app.repositories.practice_record_repo import PracticeRecordRepo
from src.app.repositories.user_personalization_repo import UserPersonalizationRepo
from src.app.services.patterns.practice_service import PracticeService
from src.app.services.patterns.scorer import Observation
from src.app.services.patterns.snapshot_service import PatternSnapshotService
from tests._fakes.fake_dynamodb import FakeAioSession, FakeTable

USER = "test-user-123"
OTHER = "someone-else"
OBSERVATIONS = "mc_pattern_observations-test"
SNAPSHOTS = "mc_pattern_snapshots-test"
RECORDS = "mc_practice_records-test"
PREFS = "mc_user_personalization-test"
LEGACY = "mc_practice_completions-test"
START = NOW + timedelta(seconds=2)

RECOMMEND = "/api/echo/recommend-practice"
COMPLETE = "/api/practice/complete"


class _SpyEmitter:
    def __init__(self) -> None:
        self.events: List[Dict[str, Any]] = []

    def emit(self, event_name: str, *, user_hash: str, **fields: Any) -> None:
        self.events.append({"event": event_name, "user_hash": user_hash, **fields})

    def names(self) -> List[str]:
        return [e["event"] for e in self.events]


class _Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self):
        return self.now


class _User:
    def __init__(self) -> None:
        self.id = USER

    async def __call__(self) -> Dict[str, Any]:
        return {"id": self.id, "sub": self.id}


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    monkeypatch.setenv("DYNAMODB_PATTERN_OBSERVATIONS_TABLE", OBSERVATIONS)
    monkeypatch.setenv("DYNAMODB_PATTERN_SNAPSHOTS_TABLE", SNAPSHOTS)
    monkeypatch.setenv("DYNAMODB_PRACTICE_RECORDS_TABLE", RECORDS)
    monkeypatch.setenv("DYNAMODB_USER_PERSONALIZATION_TABLE", PREFS)
    monkeypatch.setenv("DYNAMODB_PRACTICE_COMPLETIONS_TABLE", LEGACY)
    tables = {
        OBSERVATIONS: FakeTable(primary_key=["user_id", "sk"]),
        SNAPSHOTS: FakeTable(primary_key=["user_id", "sk"]),
        RECORDS: FakeTable(primary_key=["user_id", "sk"]),
        PREFS: FakeTable(primary_key=["user_id"]),
        LEGACY: FakeTable(primary_key=["user_id", "completion_id"]),
    }
    sess = FakeAioSession(tables)
    observations = PatternObservationRepo(session=sess)
    snapshots = PatternSnapshotService(
        observations, snapshots=PatternSnapshotRepo(session=sess)
    )
    prefs = UserPersonalizationRepo(session=sess)
    return {
        "tables": tables,
        "observations": observations,
        "snapshots": snapshots,
        "prefs": prefs,
        "legacy": PracticeCompletionRepo(session=sess),
        "service": PracticeService(
            PracticeRecordRepo(session=sess), snapshots=snapshots, prefs=prefs
        ),
        "emitter": _SpyEmitter(),
        "clock": _Clock(),
        "user": _User(),
    }


@pytest.fixture
def client(env: Dict[str, Any]) -> Iterator[TestClient]:
    overrides: Dict[Any, Any] = {
        get_current_user: env["user"],
        get_practice_service: lambda: env["service"],
        get_telemetry_emitter: lambda: env["emitter"],
        get_clock: lambda: env["clock"],
        get_legacy_completion_repo: lambda: env["legacy"],
    }
    app.dependency_overrides.update(overrides)
    try:
        with TestClient(app) as c:
            yield c
    finally:
        for dep in overrides:
            app.dependency_overrides.pop(dep, None)


# ── helpers ─────────────────────────────────────────────────────────────────


def _store(env: Dict[str, Any], observations: List[Observation], tag: str = "") -> None:
    async def run() -> None:
        for i, o in enumerate(observations):
            common = dict(
                user_id=env["user"].id,
                source_id=f"msg{tag}{i}",
                source_version=1,
                source_type="chat",
                observed_at=o.observed_at,
            )
            rec = ObservationRecord(
                **common,
                loop_family=o.family,
                raw_level=o.raw_level,
                confidence=0.9,
                evidence_start=0,
                evidence_end=5,
                pattern_tags=list(o.pattern_tags),
                extractor_version="test",
                config_version="rr-1.1",
            )
            src = SourceRecord(
                **common,
                status="complete",
                observation_count=1,
                extractor_version="test",
                processed_at=o.observed_at,
            )
            await env["observations"].save_source_result(src, [rec])

    asyncio.run(run())


def _snapshot(env: Dict[str, Any]):
    return asyncio.run(env["snapshots"].current(env["user"].id, now=env["clock"].now))


def _seed(env: Dict[str, Any], case: str) -> Any:
    _store(env, CASES[case]().observations)
    return _snapshot(env)


def _loop(snapshot: Any, family: str) -> Any:
    return next(lp for lp in snapshot.loops if lp.loop_family == family)


def _recommend(
    client: TestClient,
    snapshot: Any,
    family: str,
    key: str = "rec-key-1",
    trend: Any = "__from_snapshot__",
):
    if trend == "__from_snapshot__":
        trend = _loop(snapshot, family).trend_state
    return client.post(
        RECOMMEND,
        json={
            "snapshot_id": snapshot.snapshot_id,
            "loop_family": family,
            "trend_state": trend,
            "source_screen": "mirror_moment",
        },
        headers={"Idempotency-Key": key},
    )


def _complete(
    client: TestClient,
    rec: Dict[str, Any],
    event_id: str = "evt-1",
    helpful: Optional[bool] = None,
    headers: Optional[Dict[str, str]] = None,
):
    return client.post(
        COMPLETE,
        json={
            "completion_event_id": event_id,
            "recommendation_id": rec["recommendation_id"],
            "snapshot_id": rec["snapshot_id"],
            "practice_id": rec["practice"]["id"],
            "source_screen": "mirror_moment",
            "helpful": helpful,
        },
        headers=headers if headers is not None else {"Idempotency-Key": event_id},
    )


def _rows(env: Dict[str, Any], prefix: str) -> List[Dict[str, Any]]:
    return [
        i for i in env["tables"][RECORDS]._all_items() if i["sk"].startswith(prefix)
    ]


def _feedback(client: TestClient, completion_id: str, helpful: Any):
    return client.patch(
        f"/api/practice/completions/{completion_id}/feedback",
        json={"helpful": helpful},
    )


# ── recommend ───────────────────────────────────────────────────────────────


class TestRecommend:
    def test_section6_overwhelm_rising_returns_pool_o_first(self, client, env):
        snap = _seed(env, "section6_rising_high")
        r = _recommend(client, snap, "overwhelm")
        assert r.status_code == 200, r.text
        body = r.json()
        assert set(body) == {
            "recommendation_id",
            "snapshot_id",
            "loop_family",
            "trend_state",
            "config_version",
            "practice",
        }
        assert body["snapshot_id"] == snap.snapshot_id
        assert (body["loop_family"], body["trend_state"]) == ("overwhelm", "rising")
        assert body["config_version"] == "rr-1.1"
        assert body["practice"] == {
            "id": "breath_box_4",
            "title": "Steady your pace",
            "type": "breath",
            "duration_sec": 60,
            "steps": ["Inhale 4 -- Hold 4", "Exhale 4 -- Hold 4", "Repeat twice"],
        }

    def test_first_observed_uses_building_history_column(self, client, env):
        snap = _seed(env, "first_observation")
        r = _recommend(client, snap, "overwhelm")
        assert r.status_code == 200, r.text
        assert r.json()["trend_state"] is None
        assert r.json()["practice"]["id"] == "breath_box_4"

    @pytest.mark.parametrize(
        "family,expected",
        [
            ("grief", "heart_hand_breath"),  # softening → G2
            ("overwhelm", "breath_box_4"),
            ("pressure", "breath_4_6"),
            ("self_silencing", "speak_truth_sentence"),
            ("transition", "step_across_bridge"),
            ("agency", "key_door_list"),  # building history → A2
        ],
    )
    def test_selected_family_is_respected(self, client, env, family, expected):
        snap = _seed(env, "six_families")
        r = _recommend(client, snap, family, key=f"k-{family}")
        assert r.status_code == 200, r.text
        assert r.json()["loop_family"] == family
        assert r.json()["practice"]["id"] == expected

    def test_agency_low_recommends_from_a2(self, client, env):
        snap = _seed(env, "agency_low")
        r = _recommend(client, snap, "agency")
        assert r.status_code == 200, r.text
        assert _rows(env, "rec#")[0]["pool"] == "A2"

    def test_not_latest_snapshot_is_stale(self, client, env):
        snap = _seed(env, "first_observation")
        later = CASES["section6_rising_high"]().observations
        _store(env, later, tag="b")
        r = _recommend(client, snap, "overwhelm")
        assert r.status_code == 409
        assert r.json()["error"] == "stale_snapshot"
        assert isinstance(r.json()["message"], str)
        assert "next_eligible_at" not in r.json()

    def test_unknown_snapshot_id_is_stale(self, client, env):
        snap = _seed(env, "section6_rising_high")
        r = client.post(
            RECOMMEND,
            json={
                "snapshot_id": "snap_someone_elses",
                "loop_family": "overwhelm",
                "trend_state": "rising",
                "source_screen": "mirror_moment",
            },
            headers={"Idempotency-Key": "k"},
        )
        assert r.status_code == 409
        assert r.json()["error"] == "stale_snapshot"
        assert snap.snapshot_id  # the real one still exists

    def test_family_not_in_snapshot(self, client, env):
        snap = _seed(env, "section6_rising_high")
        r = _recommend(client, snap, "grief", trend="rising")
        assert r.status_code == 422
        assert r.json()["error"] == "family_not_in_snapshot"

    def test_trend_must_match_snapshot(self, client, env):
        snap = _seed(env, "section6_rising_high")
        r = _recommend(client, snap, "overwhelm", trend="softening")
        assert r.status_code == 422
        assert r.json()["error"] == "trend_mismatch"

    def test_idempotency_key_required(self, client, env):
        snap = _seed(env, "section6_rising_high")
        r = _recommend(client, snap, "overwhelm", key="")
        assert r.status_code == 400
        assert r.json()["error"] == "idempotency_key_required"

    def test_replay_returns_original_and_stores_once(self, client, env):
        snap = _seed(env, "section6_rising_high")
        first = _recommend(client, snap, "overwhelm")
        _complete(client, first.json())  # a fresh key would rotate practice
        env["clock"].now += timedelta(minutes=5)
        second = _recommend(client, snap, "overwhelm")
        assert second.status_code == 200
        assert second.json() == first.json()
        assert len(_rows(env, "rec#")) == 1

    def test_reusing_key_for_other_request_conflicts(self, client, env):
        snap = _seed(env, "six_families")
        assert _recommend(client, snap, "grief", key="same").status_code == 200
        r = _recommend(client, snap, "pressure", key="same")
        assert r.status_code == 409
        assert r.json()["error"] == "idempotency_conflict"

    def test_other_users_recommendation_key_space_is_separate(self, client, env):
        snap = _seed(env, "section6_rising_high")
        assert _recommend(client, snap, "overwhelm", key="k").status_code == 200
        env["user"].id = OTHER
        r = _recommend(client, snap, "overwhelm", key="k")
        # Not a replay of USER's recommendation: OTHER has no such snapshot.
        assert r.json()["error"] == "stale_snapshot"

    def test_no_breathwork_excludes_breath(self, client, env):
        asyncio.run(env["prefs"].set_flags(USER, no_breathwork=True))
        snap = _seed(env, "section6_rising_high")
        r = _recommend(client, snap, "overwhelm")
        assert r.json()["practice"]["id"] == "name_and_need"

    def test_no_eligible_practice(self, client, env):
        prefs = asyncio.run(env["prefs"].get_or_default(USER))
        prefs.flags.no_breathwork = True
        prefs.disallow_types = ["cognitive"]
        asyncio.run(env["prefs"].upsert(prefs))
        snap = _seed(env, "agency_low")
        r = _recommend(client, snap, "agency")
        assert r.status_code == 409
        assert r.json() == {
            "error": "no_eligible_practice",
            "message": r.json()["message"],
        }

    def test_practice_repeatable_right_after_completion(self, client, env):
        snap = _seed(env, "six_families")
        for i in range(4):
            r = _recommend(client, _snapshot(env), "transition", key=f"k{i}")
            assert r.status_code == 200, r.text
            assert "error" not in r.json()
            done = _complete(client, r.json(), event_id=f"evt-{i}")
            assert done.status_code == 200, done.text
        # Every completion is still recorded.
        assert len(_rows(env, "cmp#")) == 4
        assert len(_rows(env, "cmt#")) == 4
        # Other families stay available.
        other = _recommend(client, snap, "pressure", key="k-other")
        assert other.status_code == 200

    def test_same_practice_can_be_completed_again(self, client, env):
        snap = _seed(env, "section6_rising_high")
        rec = _recommend(client, snap, "overwhelm", key="k1").json()
        assert _complete(client, rec).status_code == 200
        again = _recommend(client, _snapshot(env), "overwhelm", key="k2").json()
        assert _complete(client, again, event_id="evt-2").status_code == 200
        third = _recommend(client, _snapshot(env), "overwhelm", key="k3").json()
        assert _complete(client, third, event_id="evt-3").status_code == 200
        ids = [rec["practice"]["id"], again["practice"]["id"], third["practice"]["id"]]
        # Ranking rotates through the pool on immediate repeats.
        assert len(set(ids)) > 1
        assert len(_rows(env, "cmp#")) == 3

    def test_ranking_applies_immediately(self, client, env):
        snap = _seed(env, "section6_rising_high")
        rec = _recommend(client, snap, "overwhelm", key="k1").json()
        _complete(client, rec, helpful=False)
        r = _recommend(client, _snapshot(env), "overwhelm", key="k2")
        assert r.status_code == 200, r.text
        # breath_box_4: recent use −1 and a not-helpful vote → ranks last.
        assert r.json()["practice"]["id"] == "name_and_need"


# ── complete ────────────────────────────────────────────────────────────────


class TestComplete:
    def _rec(self, client, env) -> Dict[str, Any]:
        snap = _seed(env, "section6_rising_high")
        return _recommend(client, snap, "overwhelm").json()

    def test_records_completion(self, client, env):
        rec = self._rec(client, env)
        r = _complete(client, rec, helpful=True)
        assert r.status_code == 200, r.text
        body = r.json()
        assert set(body) == {"completion_id", "completed_at"}
        assert body["completed_at"] == "2026-09-28T12:00:02Z"
        (row,) = _rows(env, "cmp#")
        assert row["loop_family"] == "overwhelm"
        assert row["practice_id"] == "breath_box_4"
        assert row["helpful"] is True
        assert env["emitter"].names() == ["practice_complete", "practice_helpful"]
        assert all(USER not in str(e) for e in env["emitter"].events)

    def test_duplicate_returns_original_once(self, client, env):
        rec = self._rec(client, env)
        first = _complete(client, rec)
        env["clock"].now += timedelta(seconds=30)
        second = _complete(client, rec)
        assert second.status_code == 200
        assert second.json() == first.json()
        assert len(_rows(env, "cmp#")) == 1
        assert env["emitter"].names() == ["practice_complete"]

    def test_without_header_uses_event_id(self, client, env):
        rec = self._rec(client, env)
        assert _complete(client, rec, headers={}).status_code == 200

    def test_header_must_equal_event_id(self, client, env):
        rec = self._rec(client, env)
        r = _complete(client, rec, headers={"Idempotency-Key": "other"})
        assert r.status_code == 400
        assert r.json()["error"] == "idempotency_key_mismatch"
        assert _rows(env, "cmp#") == []

    def test_event_id_reuse_for_other_completion_conflicts(self, client, env):
        snap = _seed(env, "six_families")
        a = _recommend(client, snap, "grief", key="a").json()
        b = _recommend(client, snap, "pressure", key="b").json()
        assert _complete(client, a, event_id="e").status_code == 200
        r = _complete(client, b, event_id="e")
        assert r.status_code == 409
        assert r.json()["error"] == "idempotency_conflict"

    def test_unknown_recommendation(self, client, env):
        rec = self._rec(client, env)
        r = _complete(client, {**rec, "recommendation_id": "rec_nope"})
        assert r.status_code == 404
        assert r.json()["error"] == "recommendation_not_found"

    def test_expired_recommendation_is_not_found(self, client, env):
        rec = self._rec(client, env)
        env["clock"].now += timedelta(days=30)
        r = _complete(client, rec)
        assert r.status_code == 404
        assert r.json()["error"] == "recommendation_not_found"

    def test_other_users_recommendation_is_not_found(self, client, env):
        rec = self._rec(client, env)
        env["user"].id = OTHER
        r = _complete(client, rec)
        assert r.status_code == 404
        assert r.json()["error"] == "recommendation_not_found"

    def test_practice_must_match_recommendation(self, client, env):
        rec = self._rec(client, env)
        wrong = {**rec, "practice": {**rec["practice"], "id": "breath_4_6"}}
        r = _complete(client, wrong)
        assert r.status_code == 422
        assert r.json()["error"] == "recommendation_mismatch"

    def test_completion_against_older_snapshot_is_accepted(self, client, env):
        rec = self._rec(client, env)
        _store(env, CASES["six_families"]().observations, tag="b")
        _snapshot(env)  # publishes a newer snapshot
        assert _complete(client, rec).status_code == 200

    def test_completion_and_votes_never_change_scores(self, client, env):
        rec = self._rec(client, env)
        before = _snapshot(env)
        done = _complete(client, rec, helpful=True).json()
        _feedback(client, done["completion_id"], False)
        after = _snapshot(env)
        assert after.snapshot_id == before.snapshot_id
        assert after.loops == before.loops


# ── feedback ────────────────────────────────────────────────────────────────


class TestFeedback:
    def _done(self, client, env, helpful=None) -> Dict[str, Any]:
        snap = _seed(env, "section6_rising_high")
        rec = _recommend(client, snap, "overwhelm").json()
        return _complete(client, rec, helpful=helpful).json()

    @pytest.mark.parametrize("vote", [True, False, None])
    def test_sets_vote(self, client, env, vote):
        done = self._done(client, env, helpful=True)
        r = _feedback(client, done["completion_id"], vote)
        assert r.status_code == 200, r.text
        assert r.json() == {
            "completion_id": done["completion_id"],
            "helpful": vote,
            "completed_at": done["completed_at"],
        }
        (row,) = _rows(env, "cmp#")
        assert row.get("helpful") is vote

    def test_does_not_add_completion_or_block_recommend(self, client, env):
        done = self._done(client, env)
        env["clock"].now += timedelta(hours=6)
        _feedback(client, done["completion_id"], True)
        r = _recommend(client, _snapshot(env), "overwhelm", key="k2")
        assert r.status_code == 200, r.text
        assert len(_rows(env, "cmp#")) == 1

    def test_unknown_completion(self, client, env):
        r = _feedback(client, "cmp_nope", True)
        assert r.status_code == 404
        assert r.json()["error"] == "completion_not_found"

    def test_other_users_completion_is_not_found(self, client, env):
        done = self._done(client, env)
        env["user"].id = OTHER
        assert _feedback(client, done["completion_id"], True).status_code == 404

    def test_helpful_key_is_required(self, client, env):
        done = self._done(client, env)
        r = client.patch(
            f"/api/practice/completions/{done['completion_id']}/feedback", json={}
        )
        assert r.status_code == 422

    def test_emits_vote_telemetry(self, client, env):
        done = self._done(client, env)
        _feedback(client, done["completion_id"], False)
        assert env["emitter"].names()[-1] == "practice_not_helpful"


class TestLegacyHelpfulAlias:
    def test_updates_rr11_completion(self, client, env):
        snap = _seed(env, "section6_rising_high")
        rec = _recommend(client, snap, "overwhelm").json()
        done = _complete(client, rec).json()
        r = client.patch(
            f"/api/practice/complete/{done['completion_id']}/helpful",
            json={"helpful": True},
        )
        assert r.status_code == 200
        assert r.json()["data"]["completion_id"] == done["completion_id"]
        assert _rows(env, "cmp#")[0]["helpful"] is True

    def test_updates_v1_completion(self, client, env):
        from urllib.parse import quote

        legacy = PracticeCompletion(
            user_id=USER, loop_id="pressure", practice_id="breath_4_6"
        )
        asyncio.run(env["legacy"].put(legacy))
        r = client.patch(
            f"/api/practice/complete/{quote(legacy.completion_id, safe='')}/helpful",
            json={"helpful": False},
        )
        assert r.status_code == 200
        (row,) = env["tables"][LEGACY]._all_items()
        assert row["helpful"] is False

    def test_unknown_id(self, client, env):
        r = client.patch("/api/practice/complete/nope/helpful", json={"helpful": True})
        assert r.status_code == 404
        assert r.json()["error"] == "completion_not_found"
