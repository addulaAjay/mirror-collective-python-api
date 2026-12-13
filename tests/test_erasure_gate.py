"""Reads after account deletion return nothing (handoff §14).

Cognito access tokens are verified locally (JWT signature + expiry), so a
deleted account's token keeps working for up to an hour. The bulk delete
runs as a job after the request, so every Reflection Room route checks the
account's ``~erased`` marker first and refuses it with 401, before any
handler, repo read or snapshot publish runs.
"""

from __future__ import annotations

from typing import Iterator

import pytest
from fastapi.testclient import TestClient

from src.app.api import erasure_gate
from src.app.api.erasure_gate import is_account_erased as real_is_account_erased
from src.app.core.security import get_current_user
from src.app.handler import app
from src.app.repositories.pattern_observation_repo import PatternObservationRepo
from tests._fakes.fake_dynamodb import FakeAioSession, FakeTable

ERASED = "erased-user"
LIVE = "live-user"

ROUTES = [
    ("GET", "/api/echo/snapshot"),
    ("POST", "/api/echo/recommend-practice"),
    ("POST", "/api/practice/complete"),
    ("PATCH", "/api/practice/completions/c1/feedback"),
    ("PATCH", "/api/practice/complete/c1/helpful"),
    ("POST", "/api/reflection/quiz"),
    ("PUT", "/api/me/reflection/room"),
    ("GET", "/api/me/preferences"),
    ("PUT", "/api/me/preferences/flags"),
    ("POST", "/api/me/private-mode/reveal"),
    # Mirror Pledge: votes are personal data tied to the account.
    ("GET", "/api/pledge/state"),
    ("POST", "/api/pledge/cycles/2027-Q1/votes"),
]


@pytest.fixture
def table() -> FakeTable:
    t = FakeTable(["user_id", "sk"])
    t._items[(ERASED, "~erased")] = {"user_id": ERASED, "sk": "~erased"}
    return t


@pytest.fixture
def gate(monkeypatch, table: FakeTable) -> FakeTable:
    """The real check, over an in-memory observations table."""
    monkeypatch.setenv("DYNAMODB_PATTERN_OBSERVATIONS_TABLE", "obs-gate")
    session = FakeAioSession({"obs-gate": table})
    monkeypatch.setattr(
        erasure_gate, "_marker_repo", lambda: PatternObservationRepo(session=session)
    )
    monkeypatch.setattr(erasure_gate, "is_account_erased", real_is_account_erased)
    return table


def _client_as(user_id: str) -> Iterator[TestClient]:
    async def user():
        return {"id": user_id, "sub": user_id, "email": None}

    app.dependency_overrides[get_current_user] = user
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client


@pytest.fixture
def erased_client(gate) -> Iterator[TestClient]:
    yield from _client_as(ERASED)


@pytest.mark.parametrize("method,path", ROUTES)
def test_every_reflection_room_route_refuses_an_erased_account(
    erased_client: TestClient, method: str, path: str
):
    response = erased_client.request(method, path, json={})

    assert response.status_code == 401
    body = response.json()
    assert "loops" not in body and "snapshot_id" not in body
    assert "deleted" in str(body).lower()


async def test_marker_check_is_strongly_consistent(gate: FakeTable):
    assert await erasure_gate.is_account_erased(ERASED) is True
    assert await erasure_gate.is_account_erased(LIVE) is False
    assert all(kw.get("ConsistentRead") is True for _, kw in gate.read_calls)


async def test_gate_lets_a_live_account_through(gate):
    await erasure_gate.reject_erased_account({"id": LIVE})


async def test_gate_fails_closed_when_the_marker_cannot_be_read(monkeypatch):
    async def down(user_id: str) -> bool:
        raise RuntimeError("ddb down")

    monkeypatch.setattr(erasure_gate, "is_account_erased", down)
    with pytest.raises(RuntimeError):
        await erasure_gate.reject_erased_account({"id": LIVE})
