"""CognitoService.find_username_by_sub: exact ListUsers filter on sub."""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from src.app.services.cognito_service import CognitoService

pytestmark = pytest.mark.asyncio


class FakeClient:
    def __init__(self, users: List[Dict[str, Any]]) -> None:
        self.users = users
        self.kwargs: Dict[str, Any] = {}

    def list_users(self, **kwargs: Any) -> Dict[str, Any]:
        self.kwargs = kwargs
        return {"Users": self.users}


def _service(client: FakeClient) -> CognitoService:
    service = CognitoService.__new__(CognitoService)
    setattr(service, "client", client)
    setattr(service, "user_pool_id", "pool-1")
    return service


async def test_filters_on_sub_exactly_and_returns_the_username():
    client = FakeClient([{"Username": "old@example.com"}])

    name = await _service(client).find_username_by_sub("abc-123")

    assert name == "old@example.com"
    assert client.kwargs == {
        "UserPoolId": "pool-1",
        "Filter": 'sub = "abc-123"',
        "Limit": 1,
    }


async def test_returns_none_when_no_login_has_that_sub():
    assert await _service(FakeClient([])).find_username_by_sub("abc-123") is None


@pytest.mark.parametrize("bad", ["", 'x" or sub ^= "', "a\\b"])
async def test_rejects_a_sub_that_could_change_the_filter(bad):
    with pytest.raises(ValueError):
        await _service(FakeClient([])).find_username_by_sub(bad)
