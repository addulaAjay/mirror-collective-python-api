"""Integration tests for Reflection Room V1 endpoints (spec §B.3.1, §B.3.5).

Drives the FastAPI TestClient with the in-memory FakeDynamoDB shim wired in
via ``app.dependency_overrides``.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterator

import pytest
from fastapi.testclient import TestClient

from src.app.api.reflection_routes import get_idempotency, get_reflection_session_repo
from src.app.core.security import get_current_user
from src.app.handler import app
from src.app.repositories.echo_loop_state_repo import EchoLoopStateRepo
from src.app.repositories.reflection_session_repo import (
    GSI_USER_CREATED,
    ReflectionSessionRepo,
)
from src.app.services.reflection import session_lifecycle
from tests._fakes.fake_dynamodb import FakeAioSession, FakeTable
from tests._fakes.fake_idempotency import FakeIdempotencyService


# conftest.py installs a global ``mock_get_current_user(*args, **kwargs)`` whose
# variadic signature trips FastAPI's signature inspection (treats ``args`` /
# ``kwargs`` as missing query params → 422). We replace it locally with a
# correctly-typed no-arg coroutine so the request reaches the handler.
async def _fake_user_no_varargs() -> Dict[str, Any]:
    return {
        "id": "test-user-123",
        "sub": "test-user-123",
        "email": "test@example.com",
        "given_name": "Test",
        "family_name": "User",
    }


SESSIONS_TABLE = "mc_reflection_sessions-test"
LOOP_STATE_TABLE = "mc_echo_loop_state-test"


# ============================================================
# Fixtures
# ============================================================


@pytest.fixture
def fake_tables() -> Dict[str, FakeTable]:
    return {
        SESSIONS_TABLE: FakeTable(
            primary_key=["session_id"],
            indexes={GSI_USER_CREATED: ["user_id", "created_at"]},
        ),
        LOOP_STATE_TABLE: FakeTable(primary_key=["user_id", "loop_id"]),
    }


@pytest.fixture
def repos(
    fake_tables: Dict[str, FakeTable], monkeypatch: pytest.MonkeyPatch
) -> Dict[str, Any]:
    monkeypatch.setenv("DYNAMODB_REFLECTION_SESSIONS_TABLE", SESSIONS_TABLE)
    monkeypatch.setenv("DYNAMODB_ECHO_LOOP_STATE_TABLE", LOOP_STATE_TABLE)
    fake_session = FakeAioSession(fake_tables)
    return {
        "sessions": ReflectionSessionRepo(session=fake_session),
        "loop_states": EchoLoopStateRepo(session=fake_session),
    }


@pytest.fixture
def idempotency() -> FakeIdempotencyService:
    return FakeIdempotencyService()


@pytest.fixture
def client(
    repos: Dict[str, Any], idempotency: FakeIdempotencyService
) -> Iterator[TestClient]:
    """TestClient with the fake repos + clean auth wired into FastAPI."""
    app.dependency_overrides[get_current_user] = _fake_user_no_varargs
    app.dependency_overrides[get_reflection_session_repo] = lambda: repos["sessions"]
    app.dependency_overrides[get_idempotency] = lambda: idempotency
    try:
        with TestClient(app) as c:
            yield c
    finally:
        app.dependency_overrides.pop(get_reflection_session_repo, None)
        app.dependency_overrides.pop(get_idempotency, None)


CANONICAL_SPIRAL = {
    "answers": {
        "q1": "hopeful",
        "q2": "inspiration",
        "q3": "spiral",
        "q4": "insight",
    }
}


# ============================================================
# POST /reflection/quiz — happy path
# ============================================================


class TestQuizHappyPath:
    def test_returns_200_with_motif_payload(self, client: TestClient):
        response = client.post("/api/reflection/quiz", json=CANONICAL_SPIRAL)
        assert response.status_code == 200
        body = response.json()
        assert body["success"] is True
        data = body["data"]
        assert "session_id" in data
        motif = data["motif"]
        assert motif["motif_id"] == "spiral"
        assert motif["motif_name"] == "Spiral"
        assert motif["room_skin"] == "Spiral Room"
        assert motif["override_allowed"] is False

    def test_quiz_never_seeds_or_resets_patterns(self, client: TestClient, repos):
        """Handoff V1.1 §1/§8/§14: the quiz assigns a motif only. It must not
        create loop rows, and a retake must not wipe existing ones."""
        import asyncio

        from src.app.models.echo_loop_state import EchoLoopState

        existing = EchoLoopState(
            user_id="test-user-123",
            loop_id="grief",
            tone_state="steady",
            intensity_score=0.5,
            intensity_label="Medium",
            last_seen="2026-05-03T20:10:00Z",
        )
        asyncio.run(repos["loop_states"].upsert(existing))

        response = client.post("/api/reflection/quiz", json=CANONICAL_SPIRAL)
        assert response.status_code == 200

        loops = asyncio.run(repos["loop_states"].query_by_user("test-user-123"))
        assert [s.loop_id for s in loops] == ["grief"]
        assert loops[0].intensity_score == 0.5

    def test_writes_session_row_with_expires_at(self, client: TestClient, repos):
        import asyncio

        response = client.post("/api/reflection/quiz", json=CANONICAL_SPIRAL)
        assert response.status_code == 200

        latest = asyncio.run(repos["sessions"].get_latest_for_user("test-user-123"))
        assert latest is not None
        assert latest.motif_id == "spiral"
        assert latest.expires_at  # populated from default tz
        assert latest.user_tz == "America/New_York"
        assert latest.quiz_answers == CANONICAL_SPIRAL["answers"]


# ============================================================
# POST /reflection/quiz — invalid input
# ============================================================


class TestQuizValidation:
    def test_invalid_q1_answer_returns_422(self, client: TestClient):
        # Pydantic Literal mismatch → FastAPI 422.
        response = client.post(
            "/api/reflection/quiz",
            json={
                "answers": {
                    "q1": "purple",
                    "q2": "inspiration",
                    "q3": "spiral",
                    "q4": "insight",
                }
            },
        )
        assert response.status_code == 422

    def test_missing_question_returns_422(self, client: TestClient):
        response = client.post(
            "/api/reflection/quiz",
            json={"answers": {"q1": "hopeful", "q2": "inspiration", "q3": "spiral"}},
        )
        assert response.status_code == 422


# ============================================================
# POST /reflection/quiz — session reuse / overwrite (spec §6.1)
# ============================================================


class TestSessionReuse:
    def test_same_answers_within_active_session_reuses_session(
        self, client: TestClient
    ):
        first = client.post("/api/reflection/quiz", json=CANONICAL_SPIRAL).json()
        second = client.post("/api/reflection/quiz", json=CANONICAL_SPIRAL).json()
        assert first["data"]["session_id"] == second["data"]["session_id"]

    def test_retake_with_different_answers_starts_a_new_session(
        self, client: TestClient, repos
    ):
        """Handoff V1.1 §8: each successful assignment starts its own 24h window
        (Recalibrate). The previous session row is left as it was."""
        import asyncio

        first = client.post("/api/reflection/quiz", json=CANONICAL_SPIRAL).json()
        first_id = first["data"]["session_id"]

        # Different answers → mirror motif (q3=mirror → reflection tag).
        second_payload = {
            "answers": {"q1": "numb", "q2": "peace", "q3": "mirror", "q4": "presence"}
        }
        second = client.post("/api/reflection/quiz", json=second_payload).json()
        assert second["data"]["session_id"] != first_id
        assert second["data"]["motif_session"]["id"] == second["data"]["session_id"]
        assert second["data"]["motif"]["motif_id"] == "mirror"

        latest = asyncio.run(repos["sessions"].get_latest_for_user("test-user-123"))
        assert latest is not None
        assert latest.session_id == second["data"]["session_id"]
        previous = asyncio.run(repos["sessions"].get(first_id))
        assert previous is not None and previous.motif_id == "spiral"

    def test_session_after_midnight_creates_new_session(
        self, client: TestClient, repos, monkeypatch: pytest.MonkeyPatch
    ):
        import asyncio

        # Submit once.
        first = client.post("/api/reflection/quiz", json=CANONICAL_SPIRAL).json()
        first_id = first["data"]["session_id"]

        # Force the existing session to look expired by rewriting expires_at into the past.
        latest = asyncio.run(repos["sessions"].get(first_id))
        assert latest is not None
        latest.expires_at = "2026-01-01T00:00:00Z"
        asyncio.run(repos["sessions"].put(latest))

        # Re-submit — should create a brand-new session row.
        second = client.post("/api/reflection/quiz", json=CANONICAL_SPIRAL).json()
        assert second["data"]["session_id"] != first_id


# ============================================================
# POST /reflection/quiz — rr-1.1 motif_session (handoff V1.1 §8–9)
# ============================================================


def _quiz(q1: str, q2: str, q3: str, q4: str) -> Dict[str, Any]:
    return {"answers": {"q1": q1, "q2": q2, "q3": q3, "q4": q4}}


class TestMotifSessionV11:
    def test_returns_motif_session_with_24h_window(self, client: TestClient):
        data = client.post("/api/reflection/quiz", json=CANONICAL_SPIRAL).json()["data"]
        ms = data["motif_session"]
        assert set(ms) == {
            "id",
            "motif_id",
            "motif_name",
            "why_text",
            "assigned_at",
            "expires_at",
        }
        assert ms["id"] == data["session_id"]
        assert ms["motif_id"] == "spiral"
        assert ms["motif_name"] == "Spiral"
        assert ms["why_text"]
        span = session_lifecycle.parse_iso(
            ms["expires_at"]
        ) - session_lifecycle.parse_iso(ms["assigned_at"])
        assert span == timedelta(hours=24)
        assert data["icon"] == "spiral"
        assert data["scores"] and all(
            isinstance(v, int) for v in data["scores"].values()
        )

    @pytest.mark.parametrize(
        "body, legacy, current",
        [
            (
                _quiz("hopeful", "inspiration", "burst", "insight"),
                "radiant_burst",
                "burst",
            ),
            (_quiz("heavy", "healing", "tear", "gentle"), "water_drop", "tear"),
            (_quiz("grounded", "clarity", "brick", "direct"), "brick_stack", "brick"),
        ],
    )
    def test_accepts_handoff_ids_and_returns_them(
        self, client: TestClient, body: Dict[str, Any], legacy: str, current: str
    ):
        response = client.post("/api/reflection/quiz", json=body)
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert data["motif_session"]["motif_id"] == current
        assert data["icon"] == current
        # The V1 block keeps the legacy id for app builds that still read it.
        assert data["motif"]["motif_id"] == legacy

    def test_legacy_q3_ids_still_accepted(self, client: TestClient):
        body = _quiz("hopeful", "inspiration", "radiant_burst", "insight")
        data = client.post("/api/reflection/quiz", json=body).json()["data"]
        assert data["motif_session"]["motif_id"] == "burst"

    def test_reuse_keeps_the_original_window(self, client: TestClient):
        first = client.post("/api/reflection/quiz", json=CANONICAL_SPIRAL).json()[
            "data"
        ]
        second = client.post("/api/reflection/quiz", json=CANONICAL_SPIRAL).json()[
            "data"
        ]
        assert second["motif_session"] == first["motif_session"]

    def test_ties_are_broken_without_asking(self, client: TestClient):
        """These answers tie flow and reflection (one of 51 tying sets). V1
        offered a chooser; V1.1 picks deterministically (alphabetical → flow)."""
        body = _quiz("curious", "stillness", "blocks", "presence")
        data = client.post("/api/reflection/quiz", json=body).json()["data"]
        assert data["motif"]["override_allowed"] is False
        assert data.get("tied_motifs") is None
        assert data["motif_session"]["motif_id"] == "waves"  # flow → Waves


# ============================================================
# POST /reflection/quiz — timezone resolution (spec §6.1)
# ============================================================


class TestTimezoneResolution:
    def test_default_tz_when_no_header(self, client: TestClient, repos):
        import asyncio

        response = client.post("/api/reflection/quiz", json=CANONICAL_SPIRAL)
        assert response.status_code == 200
        latest = asyncio.run(repos["sessions"].get_latest_for_user("test-user-123"))
        assert latest.user_tz == "America/New_York"

    def test_header_overrides_default_tz(self, client: TestClient, repos):
        import asyncio

        response = client.post(
            "/api/reflection/quiz",
            json=CANONICAL_SPIRAL,
            headers={"X-User-Timezone": "Asia/Tokyo"},
        )
        assert response.status_code == 200
        latest = asyncio.run(repos["sessions"].get_latest_for_user("test-user-123"))
        assert latest.user_tz == "Asia/Tokyo"

    def test_invalid_header_falls_back_to_default(self, client: TestClient, repos):
        import asyncio

        response = client.post(
            "/api/reflection/quiz",
            json=CANONICAL_SPIRAL,
            headers={"X-User-Timezone": "Mars/OlympusMons"},
        )
        assert response.status_code == 200
        latest = asyncio.run(repos["sessions"].get_latest_for_user("test-user-123"))
        assert latest.user_tz == "America/New_York"


# ============================================================
# PUT /me/reflection/room
# ============================================================


class TestRoomSkinOverride:
    def test_apply_session_override(self, client: TestClient, repos):
        """Submit a quiz that produces a tie, then override to a different motif."""
        import asyncio

        # First, write a session whose stored motif_payload says override_allowed=true.
        # Easiest path: bypass the quiz endpoint and put a hand-rolled session row.
        from src.app.models.reflection_session import ReflectionSession

        now = session_lifecycle.now_utc()
        created, expires, ttl = session_lifecycle.compute_session_window(
            "America/New_York", now
        )
        session = ReflectionSession(
            user_id="test-user-123",
            motif_id="spiral",
            motif_name="Spiral",
            room_skin="Spiral Room",
            motif_payload={
                "motif_id": "spiral",
                "motif_name": "Spiral",
                "icon": "🌀",
                "element": "Fire",
                "tone_tag": "Evolution / Integration",
                "why_text": "...",
                "room_skin": "Spiral Room",
                "scores": {"evolution": 5},
                "explanation": [],
                "override_allowed": True,
            },
            quiz_answers={
                "q1": "hopeful",
                "q2": "inspiration",
                "q3": "spiral",
                "q4": "insight",
            },
            scores={"evolution": 5},
            user_tz="America/New_York",
            expires_at=expires,
            created_at=created,
            updated_at=created,
            ttl=ttl,
        )
        asyncio.run(repos["sessions"].put(session))

        response = client.put(
            "/api/me/reflection/room",
            json={"motif_id": "mirror", "apply_to": "session"},
        )
        assert response.status_code == 200
        data = response.json()["data"]
        assert data["motif"]["motif_id"] == "mirror"
        assert data["motif"]["room_skin"] == "Mirror Room"
        assert data["applied_to"] == "session"

        # Stored session row reflects override.
        latest = asyncio.run(repos["sessions"].get(session.session_id))
        assert latest.room_skin_override == "Mirror Room"
        assert latest.effective_room_skin() == "Mirror Room"

    def test_override_blocked_when_override_not_allowed(
        self, client: TestClient, repos
    ):
        """Quiz produced a unique winner → override returns 403."""
        import asyncio

        # Submit normal quiz (override_allowed=False).
        client.post("/api/reflection/quiz", json=CANONICAL_SPIRAL)

        response = client.put(
            "/api/me/reflection/room",
            json={"motif_id": "mirror", "apply_to": "session"},
        )
        assert response.status_code == 403
        assert (
            "OVERRIDE" in response.text.upper() or "override" in response.text.lower()
        )

    def test_unknown_motif_id_returns_400(self, client: TestClient, repos):
        """Override target must exist in motif_mapping."""
        import asyncio

        from src.app.models.reflection_session import ReflectionSession

        now = session_lifecycle.now_utc()
        created, expires, ttl = session_lifecycle.compute_session_window(
            "America/New_York", now
        )
        # Manually persist a session with override_allowed=True so the override
        # is reachable; we expect the 400 to come from the unknown motif id.
        session = ReflectionSession(
            user_id="test-user-123",
            motif_payload={"override_allowed": True},
            quiz_answers={
                "q1": "hopeful",
                "q2": "inspiration",
                "q3": "spiral",
                "q4": "insight",
            },
            scores={"evolution": 5},
            user_tz="America/New_York",
            expires_at=expires,
            created_at=created,
            updated_at=created,
            ttl=ttl,
        )
        asyncio.run(repos["sessions"].put(session))

        response = client.put(
            "/api/me/reflection/room",
            json={"motif_id": "banana", "apply_to": "session"},
        )
        assert response.status_code == 400

    def test_override_with_no_session_returns_404(self, client: TestClient):
        """Brand-new user with no quiz session → 404."""
        response = client.put(
            "/api/me/reflection/room",
            json={"motif_id": "mirror", "apply_to": "session"},
        )
        assert response.status_code == 404


# ============================================================
# POST /reflection/quiz — idempotency (Idempotency-Key header)
# ============================================================


# A distinct answer set that scores to a different motif than CANONICAL_SPIRAL.
CANONICAL_ALT = {
    "answers": {
        "q1": "grounded",
        "q2": "clarity",
        "q3": "mirror",
        "q4": "insight",
    }
}


class TestQuizIdempotency:
    def test_retry_with_same_key_replays_response(self, client: TestClient):
        headers = {"Idempotency-Key": "quiz-key-1"}
        first = client.post(
            "/api/reflection/quiz", json=CANONICAL_SPIRAL, headers=headers
        ).json()
        second = client.post(
            "/api/reflection/quiz", json=CANONICAL_SPIRAL, headers=headers
        ).json()
        assert first == second

    def test_same_key_different_answers_replays_original(self, client: TestClient):
        """A retry reusing the key but sending different answers must NOT
        re-score or re-seed — it replays the first response verbatim."""
        headers = {"Idempotency-Key": "quiz-key-2"}
        first = client.post(
            "/api/reflection/quiz", json=CANONICAL_SPIRAL, headers=headers
        ).json()
        replay = client.post(
            "/api/reflection/quiz", json=CANONICAL_ALT, headers=headers
        ).json()
        # Original spiral motif returned despite the different payload.
        assert replay == first
        assert replay["data"]["motif"]["motif_id"] == "spiral"

    def test_no_key_scores_normally(self, client: TestClient):
        # Sanity: without a key, behavior is unchanged (still 200 + motif).
        resp = client.post("/api/reflection/quiz", json=CANONICAL_SPIRAL)
        assert resp.status_code == 200
        assert resp.json()["data"]["motif"]["motif_id"] == "spiral"

    def test_distinct_keys_score_independently(self, client: TestClient):
        a = client.post(
            "/api/reflection/quiz",
            json=CANONICAL_SPIRAL,
            headers={"Idempotency-Key": "k-a"},
        ).json()
        b = client.post(
            "/api/reflection/quiz",
            json=CANONICAL_ALT,
            headers={"Idempotency-Key": "k-b"},
        ).json()
        # Distinct keys each score their own submission (no cross-key replay).
        assert a["data"]["motif"]["motif_id"] == "spiral"
        assert b["data"]["motif"]["motif_id"] != "spiral"
