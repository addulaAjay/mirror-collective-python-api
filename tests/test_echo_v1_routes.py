"""Regression tests: the dev V1 loop-state seeder stays removed.

POST /echo/recommend-practice (rr-1.1) is covered by tests/test_practice_routes.py.

GET /echo/snapshot (rr-1.1) is covered by tests/test_echo_snapshot_routes.py.
"""

from __future__ import annotations

from typing import Any, Dict, Iterator

import pytest
from fastapi.testclient import TestClient

from src.app.api.echo_v1_routes import (
    get_echo_loop_state_repo,
    get_practice_completion_repo,
    get_reflection_session_repo,
    get_telemetry_emitter,
    get_user_personalization_repo,
)
from src.app.core.security import get_current_user
from src.app.handler import app
from src.app.repositories.echo_loop_state_repo import EchoLoopStateRepo
from src.app.repositories.practice_completion_repo import PracticeCompletionRepo
from src.app.repositories.reflection_session_repo import (
    GSI_USER_CREATED,
    ReflectionSessionRepo,
)
from src.app.repositories.user_personalization_repo import UserPersonalizationRepo
from tests._fakes.fake_dynamodb import FakeAioSession, FakeTable

SESSIONS_TABLE = "mc_reflection_sessions-test"
LOOP_STATE_TABLE = "mc_echo_loop_state-test"
COMPLETIONS_TABLE = "mc_practice_completions-test"
PREFS_TABLE = "mc_user_personalization-test"


async def _fake_user_no_varargs() -> Dict[str, Any]:
    return {
        "id": "test-user-123",
        "sub": "test-user-123",
        "email": "test@example.com",
    }


@pytest.fixture
def fake_tables() -> Dict[str, FakeTable]:
    return {
        SESSIONS_TABLE: FakeTable(
            primary_key=["session_id"],
            indexes={GSI_USER_CREATED: ["user_id", "created_at"]},
        ),
        LOOP_STATE_TABLE: FakeTable(primary_key=["user_id", "loop_id"]),
        COMPLETIONS_TABLE: FakeTable(
            primary_key=["user_id", "completion_id"],
            indexes={"practice_id-completed_at-index": ["practice_id", "completed_at"]},
        ),
        PREFS_TABLE: FakeTable(primary_key=["user_id"]),
    }


@pytest.fixture
def repos(fake_tables: Dict[str, FakeTable], monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DYNAMODB_REFLECTION_SESSIONS_TABLE", SESSIONS_TABLE)
    monkeypatch.setenv("DYNAMODB_ECHO_LOOP_STATE_TABLE", LOOP_STATE_TABLE)
    monkeypatch.setenv("DYNAMODB_PRACTICE_COMPLETIONS_TABLE", COMPLETIONS_TABLE)
    monkeypatch.setenv("DYNAMODB_USER_PERSONALIZATION_TABLE", PREFS_TABLE)
    sess = FakeAioSession(fake_tables)
    return {
        "sessions": ReflectionSessionRepo(session=sess),
        "loop_states": EchoLoopStateRepo(session=sess),
        "completions": PracticeCompletionRepo(session=sess),
        "prefs": UserPersonalizationRepo(session=sess),
    }


class _SpyEmitter:
    """Captures emitted events for assertion."""

    def __init__(self) -> None:
        self.events: list = []

    def emit(self, event_name: str, *, user_hash: str, **fields) -> None:
        self.events.append({"event": event_name, "user_hash": user_hash, **fields})


@pytest.fixture
def emitter() -> _SpyEmitter:
    return _SpyEmitter()


@pytest.fixture
def client(repos: Dict[str, Any], emitter: _SpyEmitter) -> Iterator[TestClient]:
    app.dependency_overrides[get_current_user] = _fake_user_no_varargs
    app.dependency_overrides[get_reflection_session_repo] = lambda: repos["sessions"]
    app.dependency_overrides[get_echo_loop_state_repo] = lambda: repos["loop_states"]
    app.dependency_overrides[get_practice_completion_repo] = lambda: repos[
        "completions"
    ]
    app.dependency_overrides[get_user_personalization_repo] = lambda: repos["prefs"]
    app.dependency_overrides[get_telemetry_emitter] = lambda: emitter
    try:
        with TestClient(app) as c:
            yield c
    finally:
        app.dependency_overrides.pop(get_reflection_session_repo, None)
        app.dependency_overrides.pop(get_echo_loop_state_repo, None)
        app.dependency_overrides.pop(get_practice_completion_repo, None)
        app.dependency_overrides.pop(get_user_personalization_repo, None)
        app.dependency_overrides.pop(get_telemetry_emitter, None)


# ============================================================
# POST /dev/echo/loop-state — removed (V1.1 loop data comes only from chat)
# ============================================================


class TestDevSeedEndpointRemoved:
    """The seeder's gate read ENVIRONMENT, which serverless.yml never sets,
    so it was live in production. Loop data now comes only from the user's
    own chat, so the route is gone in every environment."""

    @pytest.mark.parametrize("environment", ["development", "test", "production"])
    def test_route_is_not_served(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch, environment: str
    ):
        monkeypatch.setenv("ENVIRONMENT", environment)
        response = client.post(
            "/api/dev/echo/loop-state",
            json={
                "loops": [
                    {
                        "loop_id": "pressure",
                        "tone_state": "rising",
                        "intensity_score": 0.7,
                    }
                ]
            },
        )
        assert response.status_code == 404

    def test_no_dev_route_is_registered(self):
        paths = {getattr(r, "path", "") for r in app.routes}
        assert not [p for p in paths if p.startswith("/api/dev/")]
