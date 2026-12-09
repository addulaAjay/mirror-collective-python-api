"""Account deletion cannot lose the Reflection Room erasure (M2a).

The erasure used to be requested after the Cognito delete. A Lambda that died
between the two left no ``~erased`` marker and no job, and the client's retry
failed on admin_delete_user because the login was already gone. So the data
was never erased.

Now the erasure (marker + queued job) is requested first, and a retry treats
Cognito's UserNotFound as "already deleted" and requests the erasure again.
These tests kill the request at each step and then retry.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Set

import pytest

from src.app.controllers import auth_controller as module
from src.app.core.exceptions import UserNotFoundError

pytestmark = pytest.mark.asyncio

USER_ID = "u1"
EMAIL = "p@example.com"


class LambdaDied(BaseException):
    """The runtime killed the invocation: nothing after this point runs, and
    no ``except Exception`` in the code under test can catch it."""


class World:
    """Cognito, the profile table and the erasure queue, with a kill switch."""

    def __init__(self) -> None:
        self.cognito_users: Set[str] = {EMAIL}
        # Cognito's own record of which login belongs to which sub.
        self.username_by_sub: Dict[str, str] = {USER_ID: EMAIL}
        self.lookup_error: Optional[Exception] = None
        self.profiles: Set[str] = {USER_ID}
        self.erasures: List[str] = []
        self.calls: List[str] = []
        self.die_at: Optional[str] = None

    def _maybe_die(self, point: str) -> None:
        if self.die_at == point:
            self.die_at = None  # only the first attempt dies
            raise LambdaDied(point)

    # erasure requester
    async def request(self, user_id: str) -> bool:
        self.calls.append("erasure")
        self._maybe_die("before_erasure")
        self.erasures.append(user_id)
        self._maybe_die("after_erasure")
        return True

    # cognito
    async def admin_delete_user(self, email: str) -> dict:
        self.calls.append("cognito")
        self._maybe_die("before_cognito")
        if email not in self.cognito_users:
            raise UserNotFoundError("User not found")
        self.cognito_users.discard(email)
        self._maybe_die("after_cognito")
        return {}

    async def find_username_by_sub(self, sub: str) -> Optional[str]:
        self.calls.append("lookup")
        if self.lookup_error:
            raise self.lookup_error
        name = self.username_by_sub.get(sub)
        return name if name in self.cognito_users else None

    # users table
    async def get_user_profile(self, user_id: str) -> Any:
        if user_id not in self.profiles:
            return None
        return type("Profile", (), {"email": EMAIL})()

    async def delete_user_account(self, user_id: str) -> None:
        self.calls.append("profile")
        self._maybe_die("before_profile")
        self.profiles.discard(user_id)
        self._maybe_die("after_profile")


def _controller(world: World, monkeypatch) -> Any:
    monkeypatch.setattr(module, "get_account_erasure_requester", lambda: world)
    controller = module.AuthController.__new__(module.AuthController)
    # setattr keeps mypy from checking the fake against the real services.
    setattr(controller, "cognito_service", world)
    setattr(controller, "user_service", world)
    return controller


# The app authenticates with an access token: no email claim.
ACCESS_TOKEN_USER = {"sub": USER_ID}
ID_TOKEN_USER = {"id": USER_ID, "email": EMAIL}


async def test_erasure_is_requested_before_the_cognito_user_is_deleted(monkeypatch):
    world = World()

    result = await _controller(world, monkeypatch).delete_account(ACCESS_TOKEN_USER)

    assert result.success is True
    assert world.calls.index("erasure") < world.calls.index("cognito")
    assert world.erasures == [USER_ID]
    assert not world.cognito_users and not world.profiles


@pytest.mark.parametrize(
    "die_at",
    [
        "before_erasure",
        "after_erasure",
        "before_cognito",
        "after_cognito",
        "before_profile",
        "after_profile",
    ],
)
@pytest.mark.parametrize("user", [ACCESS_TOKEN_USER, ID_TOKEN_USER])
async def test_a_crash_at_any_step_never_loses_the_erasure(monkeypatch, die_at, user):
    world = World()
    world.die_at = die_at
    controller = _controller(world, monkeypatch)

    with pytest.raises(LambdaDied):
        await controller.delete_account(user)

    # Whenever the login is gone, the erasure was already requested.
    if not world.cognito_users:
        assert USER_ID in world.erasures, f"login deleted, erasure lost ({die_at})"

    # The client retries with the same (still valid) access token.
    retry = await controller.delete_account(user)

    assert USER_ID in world.erasures
    assert not world.cognito_users
    if world.profiles:  # the profile survived the crash, so the retry ran fully
        pytest.fail(f"profile left behind after retry ({die_at})")
    # The retry reports success unless the crash removed everything needed
    # to identify the account (profile gone, no email claim): by then the
    # erasure was requested and the login deleted, so nothing is lost.
    if user is ID_TOKEN_USER or die_at != "after_profile":
        assert retry.success is True, die_at


async def test_retry_after_cognito_is_gone_treats_not_found_as_deleted(monkeypatch):
    world = World()
    world.cognito_users.clear()  # an earlier attempt deleted the login and died

    result = await _controller(world, monkeypatch).delete_account(ACCESS_TOKEN_USER)

    assert result.success is True
    assert world.erasures == [USER_ID]
    assert not world.profiles


async def test_other_cognito_errors_still_fail_the_deletion(monkeypatch):
    world = World()

    async def throttled(email: str) -> dict:
        raise RuntimeError("cognito down")

    world.admin_delete_user = throttled  # type: ignore[method-assign]
    controller = _controller(world, monkeypatch)

    with pytest.raises(RuntimeError):
        await controller.delete_account(ACCESS_TOKEN_USER)

    # The login and the profile are intact; the retry finishes the job.
    assert world.profiles == {USER_ID}


async def test_login_with_a_different_username_is_found_by_sub(monkeypatch):
    # The profile's email no longer matches the Cognito username (changed
    # address, case drift). Deleting by email says "not found", but the login
    # is alive: it must be found by sub and deleted, not reported as gone.
    world = World()
    world.cognito_users = {"old@example.com"}
    world.username_by_sub = {USER_ID: "old@example.com"}

    result = await _controller(world, monkeypatch).delete_account(ACCESS_TOKEN_USER)

    assert result.success is True
    assert not world.cognito_users, "the live login survived the deletion"
    assert world.erasures == [USER_ID]


async def test_not_found_by_email_and_lookup_fails_does_not_report_success(monkeypatch):
    world = World()
    world.cognito_users = {"old@example.com"}
    world.username_by_sub = {USER_ID: "old@example.com"}
    world.lookup_error = RuntimeError("cognito down")
    controller = _controller(world, monkeypatch)

    with pytest.raises(RuntimeError):
        await controller.delete_account(ACCESS_TOKEN_USER)

    # Not reported as deleted; the login and profile are kept for the retry.
    assert world.cognito_users == {"old@example.com"}
    assert world.profiles == {USER_ID}


async def test_another_users_login_with_the_profile_email_is_never_deleted(monkeypatch):
    # The profile still says p@example.com, but that address is now another
    # user's Cognito username (reused / case-insensitive collision). Only the
    # login whose sub is this user's may be deleted.
    world = World()
    world.cognito_users = {EMAIL, "mine@example.com"}
    world.username_by_sub = {USER_ID: "mine@example.com", "someone-else": EMAIL}

    result = await _controller(world, monkeypatch).delete_account(ACCESS_TOKEN_USER)

    assert result.success is True
    assert world.cognito_users == {EMAIL}, "deleted the wrong user's login"


@pytest.mark.parametrize("die_at", ["before_cognito", "after_cognito"])
async def test_a_crash_on_the_sub_path_is_finished_by_the_retry(monkeypatch, die_at):
    world = World()
    world.cognito_users = {"old@example.com"}
    world.username_by_sub = {USER_ID: "old@example.com"}
    world.die_at = die_at
    controller = _controller(world, monkeypatch)

    with pytest.raises(LambdaDied):
        await controller.delete_account(ACCESS_TOKEN_USER)
    retry = await controller.delete_account(ACCESS_TOKEN_USER)

    assert retry.success is True
    assert not world.cognito_users and not world.profiles
    assert USER_ID in world.erasures
