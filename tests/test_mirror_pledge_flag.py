"""Mirror Pledge V2 rollout flag (core/feature_flags.py).

Votes are durable records tied to real donations, so the flag must fail
closed: off in production until PROD_MIRROR_PLEDGE_ENABLED is set, on for the
internal testers meanwhile, and never for an unknown caller. It surfaces as
``features.mirror_pledge_enabled`` on GET /api/subscriptions/status.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from src.app.core import feature_flags as ff


@pytest.fixture(autouse=True)
def _no_env_allowlists(monkeypatch):
    for var in ("FEATURE_TESTER_IDS", "MIRROR_PLEDGE_TESTER_IDS"):
        monkeypatch.delenv(var, raising=False)


class TestGlobalSwitch:
    def test_defaults_to_off(self):
        # If this ever defaults on, voting opens to everyone unannounced.
        assert ff.MIRROR_PLEDGE_ENABLED is False

    def test_hidden_from_an_ordinary_user_by_default(self):
        assert ff.mirror_pledge_enabled_for("someone") is False

    def test_global_switch_opens_it_to_everyone(self):
        with patch.object(ff, "MIRROR_PLEDGE_ENABLED", True):
            assert ff.mirror_pledge_enabled_for("anyone") is True
            assert ff.mirror_pledge_enabled_for(None) is True


class TestTesterAllowlist:
    def test_internal_testers_see_it_without_any_env(self):
        for uid in ff._DEFAULT_TESTER_IDS:
            assert ff.mirror_pledge_enabled_for(uid) is True, uid

    def test_stacey_pilot_accounts_are_not_included(self):
        # Each feature's pilot is its own decision; pledge has not been
        # offered to the pilot accounts.
        for uid in ff._STACEY_PILOT_IDS:
            assert ff.mirror_pledge_enabled_for(uid) is False, uid

    def test_per_feature_env_list_overrides(self, monkeypatch):
        monkeypatch.setenv("MIRROR_PLEDGE_TESTER_IDS", "only-this-one")
        assert ff.mirror_pledge_enabled_for("only-this-one") is True
        assert (
            ff.mirror_pledge_enabled_for("84289458-e081-70f8-a76f-859cc488fdde")
            is False
        )

    def test_shared_env_list_applies(self, monkeypatch):
        monkeypatch.setenv("FEATURE_TESTER_IDS", "shared-1")
        assert ff.mirror_pledge_enabled_for("shared-1") is True

    def test_no_user_id_is_not_a_tester(self):
        assert ff.mirror_pledge_enabled_for(None) is False
        assert ff.mirror_pledge_enabled_for("") is False

    def test_returns_a_real_bool(self, monkeypatch):
        monkeypatch.setenv("MIRROR_PLEDGE_TESTER_IDS", "u-1")
        for uid in ["u-1", "u-2", None, ""]:
            assert isinstance(ff.mirror_pledge_enabled_for(uid), bool)


class TestIndependentOfOtherFlags:
    def test_reflection_room_on_does_not_open_pledge(self):
        with (
            patch.object(ff, "REFLECTION_ROOM_ENABLED", True),
            patch.object(ff, "ECHO_INBOX_ENABLED", True),
        ):
            assert ff.mirror_pledge_enabled_for("someone") is False

    def test_pledge_on_does_not_open_reflection_room(self):
        with patch.object(ff, "MIRROR_PLEDGE_ENABLED", True):
            assert ff.reflection_room_enabled_for("someone") is False


def _profile():
    return SimpleNamespace(
        subscription_tier="core",
        subscription_status="active",
        trial_expires_at=None,
        echo_vault_quota_gb=50,
        echo_vault_used_gb=0,
        primary_subscription_id=None,
        storage_subscription_id=None,
        has_used_trial=True,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_subscription_status_exposes_the_flag(enabled):
    from src.app.api import subscription_routes as sr

    with (
        patch.object(
            sr.dynamodb_service, "get_user_profile", AsyncMock(return_value=_profile())
        ),
        patch.object(
            sr, "mirror_pledge_enabled_for", lambda uid: enabled and uid == "u1"
        ),
    ):
        result = await sr.get_subscription_status(current_user={"id": "u1"})

    assert result["data"]["features"]["mirror_pledge_enabled"] is enabled
