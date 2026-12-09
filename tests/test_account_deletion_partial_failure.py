"""Account deletion when only half of it succeeds.

Deletion spans two systems: the Cognito user, then the DynamoDB profile.
Cognito goes first on purpose — removing the login is the part the user is
actually asking for.

If the profile delete then fails, the old code logged the error and re-raised.
The user was told deletion failed and invited to retry, but their Cognito user
was already gone: the retry cannot succeed, and the profile row survives
indefinitely. Production held 25 such orphans on 2026-12-02, and
get_user_by_email could resolve a live address to one of them.

Access is gone the moment Cognito succeeds, so that is the outcome to report.
The leftover row is an operational problem, not something to hand the user.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest

from src.app.controllers.auth_controller import AuthController

USER = {"id": "user-1", "email": "person@example.com"}


def _controller(profile_delete_raises: bool = False):
    cognito = MagicMock()
    cognito.admin_delete_user = AsyncMock(return_value={})
    # The login is resolved by sub; its username is the profile email here.
    cognito.find_username_by_sub = AsyncMock(return_value=USER["email"])
    users = MagicMock()
    users.get_user_profile = AsyncMock(return_value=MagicMock(email=USER["email"]))
    users.delete_user_account = AsyncMock(
        side_effect=RuntimeError("dynamo down") if profile_delete_raises else None
    )
    controller = AuthController.__new__(AuthController)
    controller.cognito_service = cognito
    controller.user_service = users
    return controller, cognito, users


class TestBothHalvesSucceed:
    async def test_reports_success(self):
        controller, cognito, users = _controller()

        result = await controller.delete_account(USER)

        assert result.success is True
        cognito.admin_delete_user.assert_awaited_once()
        users.delete_user_account.assert_awaited_once()


class TestProfileDeleteFailsAfterCognitoSucceeds:
    async def test_still_reports_success_because_access_is_gone(self):
        # The login no longer exists. Telling the user it failed sends them to
        # retry something that cannot work.
        controller, cognito, _ = _controller(profile_delete_raises=True)

        result = await controller.delete_account(USER)

        assert result.success is True
        cognito.admin_delete_user.assert_awaited_once()

    async def test_does_not_raise(self):
        controller, _, _ = _controller(profile_delete_raises=True)

        await controller.delete_account(USER)  # must not propagate

    async def test_logs_the_orphan_loudly_with_the_user_id(self, caplog):
        # The row has to be findable afterwards; this log is the only trace.
        controller, _, _ = _controller(profile_delete_raises=True)

        with caplog.at_level("ERROR"):
            await controller.delete_account(USER)

        orphan_logs = [r for r in caplog.records if "user-1" in r.message]
        assert orphan_logs, "the leftover profile must be logged with its id"
        assert any("orphan" in r.message.lower() for r in orphan_logs)


class TestCognitoDeleteFails:
    async def test_reports_failure_and_leaves_the_profile_alone(self):
        # Nothing was removed, so the account is intact and the user should be
        # told so — and the profile must not be deleted.
        controller, cognito, users = _controller()
        cognito.admin_delete_user = AsyncMock(side_effect=RuntimeError("cognito down"))

        with pytest.raises(Exception):
            await controller.delete_account(USER)

        users.delete_user_account.assert_not_awaited()
