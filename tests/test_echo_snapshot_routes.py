"""GET /api/echo/snapshot — rr-1.1 contract (handoff §5–§7, §13, §14).

Every shared fixture scenario is replayed through real storage (fake DDB) and
the HTTP route, then compared with the committed fixture and run through a
port of the app's strict parser.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterator

import pytest
from fastapi.testclient import TestClient

from scripts.generate_rr_fixtures import CASES, FIXTURES_DIR, NOW
from src.app.api.echo_snapshot_routes import (
    get_analysis_recovery,
    get_clock,
    get_pattern_snapshot_service,
    get_reflection_session_repo,
    get_telemetry_emitter,
)
from src.app.core.security import get_current_user
from src.app.handler import app
from src.app.models.pattern_observation import ObservationRecord, SourceRecord
from src.app.models.reflection_session import ReflectionSession
from src.app.repositories.pattern_observation_repo import PatternObservationRepo
from src.app.repositories.pattern_snapshot_repo import PatternSnapshotRepo
from src.app.repositories.reflection_session_repo import (
    GSI_USER_CREATED,
    ReflectionSessionRepo,
)
from src.app.services.patterns.capture.message import CaptureMessage
from src.app.services.patterns.capture.mode import CaptureGate, CaptureMode
from src.app.services.patterns.capture.recovery import AnalysisRecovery
from src.app.services.patterns.config import load_scoring_config
from src.app.services.patterns.snapshot_service import PatternSnapshotService
from tests._contracts.app_parse_snapshot import SnapshotContractError, parse_snapshot
from tests._fakes.fake_dynamodb import FakeAioSession, FakeTable

USER = "test-user-123"
SESSIONS = "mc_reflection_sessions-test"
OBSERVATIONS = "mc_pattern_observations-test"
SNAPSHOTS = "mc_pattern_snapshots-test"
# Fixtures are generated with generated_at = scoring time + 2s.
FIXTURE_CLOCK_OFFSET = timedelta(seconds=2)


async def _fake_user() -> Dict[str, Any]:
    return {"id": USER, "sub": USER, "email": "test@example.com"}


class _SpyEmitter:
    def __init__(self) -> None:
        self.events: list = []

    def emit(self, event_name: str, *, user_hash: str, **fields) -> None:
        self.events.append({"event": event_name, "user_hash": user_hash, **fields})


class _CaptureOn:
    async def mode(self) -> CaptureMode:
        return "all"


class _Sent:
    def __init__(self) -> None:
        self.bodies: list = []

    async def __call__(self, body: str) -> None:
        self.bodies.append(body)


class _Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    monkeypatch.setenv("DYNAMODB_REFLECTION_SESSIONS_TABLE", SESSIONS)
    monkeypatch.setenv("DYNAMODB_PATTERN_OBSERVATIONS_TABLE", OBSERVATIONS)
    monkeypatch.setenv("DYNAMODB_PATTERN_SNAPSHOTS_TABLE", SNAPSHOTS)
    sess = FakeAioSession(
        {
            SESSIONS: FakeTable(
                primary_key=["session_id"],
                indexes={GSI_USER_CREATED: ["user_id", "created_at"]},
            ),
            OBSERVATIONS: FakeTable(primary_key=["user_id", "sk"]),
            SNAPSHOTS: FakeTable(primary_key=["user_id", "sk"]),
        }
    )
    observations = PatternObservationRepo(session=sess)
    snapshots = PatternSnapshotRepo(session=sess)
    sent = _Sent()
    return {
        "sessions": ReflectionSessionRepo(session=sess),
        "observations": observations,
        "snapshots": snapshots,
        "service": PatternSnapshotService(observations, snapshots=snapshots),
        "sent": sent,
        "recovery": AnalysisRecovery(
            repo=observations,
            gate=CaptureGate(_CaptureOn(), is_tester=lambda _u: True),
            send=sent,
            cfg=load_scoring_config(),
        ),
        "emitter": _SpyEmitter(),
        "clock": _Clock(NOW + FIXTURE_CLOCK_OFFSET),
    }


@pytest.fixture
def client(env: Dict[str, Any]) -> Iterator[TestClient]:
    overrides: Dict[Any, Any] = {
        get_current_user: _fake_user,
        get_reflection_session_repo: lambda: env["sessions"],
        get_pattern_snapshot_service: lambda: env["service"],
        get_telemetry_emitter: lambda: env["emitter"],
        get_clock: lambda: env["clock"],
        get_analysis_recovery: lambda: env["recovery"],
    }
    app.dependency_overrides.update(overrides)
    try:
        with TestClient(app) as c:
            yield c
    finally:
        for dep in overrides:
            app.dependency_overrides.pop(dep, None)


def _store(env: Dict[str, Any], observations, user: str = USER) -> None:
    async def run() -> None:
        for i, o in enumerate(observations):
            common = dict(
                user_id=user,
                source_id=f"msg{i}",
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


def _seed_motif(env: Dict[str, Any], expires_at: str, user: str = USER) -> None:
    session = ReflectionSession(
        session_id="motif_demo_01",
        user_id=user,
        motif_id="pyramid",
        motif_name="Pyramid",
        room_skin="Pyramid Room",
        expires_at=expires_at,
        created_at="2026-09-28T11:55:00Z",
    )
    asyncio.run(env["sessions"].put(session))


def _fixture(name: str) -> Dict[str, Any]:
    return json.loads((FIXTURES_DIR / f"{name}.json").read_text())


def _mark_pending(env: Dict[str, Any], said: datetime, marked: datetime) -> None:
    """A newer chat turn that was queued but not processed yet."""
    rec = SourceRecord.pending(
        user_id=USER,
        source_id="queued",
        source_version=1,
        source_type="chat",
        observed_at=said,
        marked_at=marked,
        conversation_id="c1",
        message_ts=said.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
    )
    asyncio.run(env["observations"].mark_pending(rec))


@pytest.mark.parametrize("name", sorted(CASES))
def test_route_reproduces_fixture(name: str, env, client: TestClient) -> None:
    case = CASES[name]()
    _store(env, case.observations)
    if case.analysis_status == "pending":
        # The enqueue's marker for a turn after the last processed one.
        said = case.now + timedelta(seconds=1)  # after the last observation
        _mark_pending(env, said=said, marked=said)
    env["clock"].now = case.now + FIXTURE_CLOCK_OFFSET
    if case.motif:
        _seed_motif(env, expires_at="2026-09-29T11:55:00Z")

    response = client.get("/api/echo/snapshot")

    assert response.status_code == 200
    body = response.json()
    expected = _fixture(name)
    assert body["snapshot_id"].startswith("snap_")
    assert {**body, "snapshot_id": None} == {**expected, "snapshot_id": None}
    parse_snapshot(body)


@pytest.mark.parametrize(
    "path", sorted(FIXTURES_DIR.glob("*.json")), ids=lambda p: Path(p).stem
)
def test_every_fixture_passes_the_app_parser(path: Path) -> None:
    parse_snapshot(json.loads(path.read_text()))


def test_app_parser_port_rejects_bad_payloads() -> None:
    good = _fixture("section6_rising_high")
    bad_cases = [
        {**good, "loops": [{**good["loops"][0], "trend_state": None}]},
        {**good, "status": "stale"},
        {**good, "loops": [{**good["loops"][0], "intensity_score": 1.5}]},
        {**good, "loops": good["loops"] * 2},
        {k: v for k, v in good.items() if k != "observed_through"},
        {"success": True, "data": good},  # envelope is not accepted
    ]
    for bad in bad_cases:
        with pytest.raises(SnapshotContractError):
            parse_snapshot(bad)


def test_no_motif_gate_expired_session_still_returns_snapshot(env, client) -> None:
    _store(env, CASES["first_observation"]().observations)
    _seed_motif(env, expires_at="2026-09-28T11:00:00Z")  # already expired

    response = client.get("/api/echo/snapshot")

    assert response.status_code == 200
    body = response.json()
    assert body["motif_session"] is None
    assert [loop["loop_family"] for loop in body["loops"]] == ["overwhelm"]


def test_no_session_and_no_evidence_is_a_valid_empty_snapshot(client) -> None:
    response = client.get("/api/echo/snapshot")
    assert response.status_code == 200
    body = parse_snapshot(response.json())
    assert body["status"] == "insufficient_evidence"
    assert body["loops"] == []
    assert body["motif_session"] is None


def test_repeat_reads_return_the_same_immutable_snapshot(env, client) -> None:
    _store(env, CASES["section6_rising_high"]().observations)
    first = client.get("/api/echo/snapshot").json()
    env["clock"].now += timedelta(minutes=10)
    second = client.get("/api/echo/snapshot").json()
    assert second["snapshot_id"] == first["snapshot_id"]
    assert second["generated_at"] == first["generated_at"]


def test_quiz_does_not_change_snapshot_identity(env, client) -> None:
    _store(env, CASES["section6_rising_high"]().observations)
    before = client.get("/api/echo/snapshot").json()
    _seed_motif(env, expires_at="2026-09-29T11:55:00Z")
    after = client.get("/api/echo/snapshot").json()
    assert after["snapshot_id"] == before["snapshot_id"]
    assert after["motif_session"]["motif_id"] == "pyramid"


def test_old_v1_keys_are_gone(env, client) -> None:
    _store(env, CASES["section6_rising_high"]().observations)
    body = client.get("/api/echo/snapshot").json()
    for key in ("success", "data", "session_id", "motif_context", "updated_at"):
        assert key not in body
    for key in ("loop_id", "tone_state", "strength", "icon", "narrative_stage"):
        assert key not in body["loops"][0]


def test_other_users_evidence_is_not_served(env, client) -> None:
    _store(env, CASES["section6_rising_high"]().observations, user="someone-else")
    body = client.get("/api/echo/snapshot").json()
    assert body["status"] == "insufficient_evidence"


def test_session_id_query_param_is_ignored(env, client) -> None:
    """The old V1 route read loops by session; rr-1.1 has no session gate."""
    _store(env, CASES["first_observation"]().observations)
    body = client.get("/api/echo/snapshot", params={"session_id": "x"}).json()
    assert body["status"] == "ready"


def test_emits_signature_view_without_pii(env, client) -> None:
    _store(env, CASES["four_mixed"]().observations)
    client.get("/api/echo/snapshot")
    [event] = env["emitter"].events
    assert event["event"] == "echo_signature_view"
    assert event["loops_count"] == 4
    assert USER not in json.dumps(event)


def test_screen_read_creates_no_observation(env, client) -> None:
    client.get("/api/echo/snapshot")
    stored = asyncio.run(
        env["observations"].list_active_since(USER, NOW - timedelta(days=60))
    )
    assert stored == []


def test_requires_authentication() -> None:
    """No bearer token → rejected by the shared auth dependency (never 200)."""
    with TestClient(app) as c:
        response = c.get("/api/echo/snapshot")
    assert response.status_code != 200


# ── analysis pending / error / Retry (final review issue 5) ─────────────


def _fail_newest(env: Dict[str, Any]) -> None:
    said = NOW + timedelta(seconds=1)
    rec = SourceRecord(
        user_id=USER,
        source_id="broken",
        source_version=1,
        source_type="chat",
        observed_at=said,
        status="error",
        observation_count=0,
        extractor_version="rr-1.1",
        processed_at=said + timedelta(seconds=5),
        error_code="model_error",
        conversation_id="c1",
        message_ts=said.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
    )
    asyncio.run(env["observations"].save_source_result(rec, []))


def test_queued_turn_reads_as_pending(env, client) -> None:
    _store(env, CASES["first_observation"]().observations)
    said = NOW + timedelta(seconds=1)
    _mark_pending(env, said=said, marked=said)
    body = parse_snapshot(client.get("/api/echo/snapshot").json())
    assert body["analysis_status"] == "pending"
    assert [loop["loop_family"] for loop in body["loops"]] == ["overwhelm"]


def test_retry_after_error_requeues_and_reports_pending(env, client) -> None:
    _store(env, CASES["first_observation"]().observations)
    _fail_newest(env)

    body = client.get("/api/echo/snapshot").json()

    parse_snapshot(body)
    assert body["analysis_status"] == "pending"
    assert [loop["loop_family"] for loop in body["loops"]] == ["overwhelm"]
    [sent] = env["sent"].bodies
    assert CaptureMessage.from_body(sent).source_id == "broken"
    assert env["emitter"].events[-1]["analysis_status"] == "pending"

    # Polling right after does not enqueue again.
    again = client.get("/api/echo/snapshot").json()
    assert again["analysis_status"] == "pending"
    assert len(env["sent"].bodies) == 1
