"""Echo Vault entitlement guard + upload-quota enforcement.

Security-critical: non-entitled tiers must be blocked from mutations (403),
reads stay open, and over-quota uploads are rejected (507). The DynamoDB /
quota calls are mocked so no AWS is touched.
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from src.app.core import entitlements as ent


def _req(method: str, path: str = "/api/echoes", body=None):
    """Fake Starlette Request. ``body`` (a dict) is returned by ``.json()``;
    None makes ``.json()`` raise, exercising the fail-closed path."""

    async def _json():
        if body is None:
            raise ValueError("no body")
        return body

    return SimpleNamespace(
        method=method,
        url=SimpleNamespace(path=path),
        json=_json,
    )


def _iso(delta: timedelta) -> str:
    return (datetime.now(timezone.utc) + delta).isoformat().replace("+00:00", "Z")


@pytest.mark.asyncio
@pytest.mark.parametrize("tier", ["trial", "core", "core_plus"])
async def test_guard_allows_entitled_tiers(tier):
    # A trial must still be within its window; paid tiers ignore the timestamp.
    profile = SimpleNamespace(
        subscription_tier=tier, trial_expires_at=_iso(timedelta(days=3))
    )
    with patch.object(
        ent._dynamodb, "get_user_profile", AsyncMock(return_value=profile)
    ):
        result = await ent.require_echo_vault_access(_req("POST"), {"id": "u1"})
    assert result == {"id": "u1"}


@pytest.mark.asyncio
@pytest.mark.parametrize("tier", ["free", "none", None, ""])
async def test_guard_blocks_non_entitled_tiers(tier):
    profile = SimpleNamespace(subscription_tier=tier)
    with patch.object(
        ent._dynamodb, "get_user_profile", AsyncMock(return_value=profile)
    ):
        with pytest.raises(HTTPException) as exc:
            await ent.require_echo_vault_access(_req("POST"), {"id": "u1"})
    assert exc.value.status_code == 403
    # Body shape is covered by TestSubscriptionRequiredDetailShape; here we
    # only need to confirm it is the ENTITLEMENT 403 and not some other 403.
    assert ent.SUBSCRIPTION_REQUIRED_MESSAGE in str(exc.value.detail)


@pytest.mark.asyncio
async def test_guard_blocks_expired_trial_before_cron_downgrades():
    # tier still reads "trial" (cron hasn't run) but the window has passed.
    profile = SimpleNamespace(
        subscription_tier="trial", trial_expires_at=_iso(timedelta(hours=-1))
    )
    with patch.object(
        ent._dynamodb, "get_user_profile", AsyncMock(return_value=profile)
    ):
        with pytest.raises(HTTPException) as exc:
            await ent.require_echo_vault_access(_req("POST"), {"id": "u1"})
    assert exc.value.status_code == 403
    # Body shape is covered by TestSubscriptionRequiredDetailShape; here we
    # only need to confirm it is the ENTITLEMENT 403 and not some other 403.
    assert ent.SUBSCRIPTION_REQUIRED_MESSAGE in str(exc.value.detail)


@pytest.mark.asyncio
async def test_guard_blocks_trial_with_missing_expiry_fail_closed():
    profile = SimpleNamespace(subscription_tier="trial", trial_expires_at=None)
    with patch.object(
        ent._dynamodb, "get_user_profile", AsyncMock(return_value=profile)
    ):
        with pytest.raises(HTTPException) as exc:
            await ent.require_echo_vault_access(_req("POST"), {"id": "u1"})
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_guard_allows_paid_tier_ignoring_trial_timestamp():
    # A paid subscriber may have a stale/expired trial_expires_at — must not block.
    profile = SimpleNamespace(
        subscription_tier="core", trial_expires_at=_iso(timedelta(days=-30))
    )
    with patch.object(
        ent._dynamodb, "get_user_profile", AsyncMock(return_value=profile)
    ):
        result = await ent.require_echo_vault_access(_req("POST"), {"id": "u1"})
    assert result == {"id": "u1"}


@pytest.mark.asyncio
async def test_guard_blocks_when_no_profile():
    with patch.object(ent._dynamodb, "get_user_profile", AsyncMock(return_value=None)):
        with pytest.raises(HTTPException) as exc:
            await ent.require_echo_vault_access(_req("PATCH"), {"id": "u1"})
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_guard_allows_reads_without_checking_tier():
    with patch.object(ent._dynamodb, "get_user_profile", AsyncMock()) as gp:
        result = await ent.require_echo_vault_access(_req("GET"), {"id": "u1"})
    assert result == {"id": "u1"}
    gp.assert_not_called()  # reads never even fetch the profile


@pytest.mark.asyncio
@pytest.mark.parametrize("upload_type", ["profile", "user_profile"])
async def test_guard_allows_account_avatar_upload_without_entitlement(upload_type):
    # Account-level avatar upload on the upload-url route: an expired user must
    # still be able to change their own profile picture. No profile fetch.
    req = _req("POST", path="/api/echoes/upload-url", body={"upload_type": upload_type})
    with patch.object(ent._dynamodb, "get_user_profile", AsyncMock()) as gp:
        result = await ent.require_echo_vault_access(req, {"id": "u1"})
    assert result == {"id": "u1"}
    gp.assert_not_called()


@pytest.mark.asyncio
async def test_guard_still_gates_echo_upload_type_when_unentitled():
    # An "echo" upload on the same route is Echo Vault content → gated.
    req = _req("POST", path="/api/echoes/upload-url", body={"upload_type": "echo"})
    profile = SimpleNamespace(subscription_tier="free")
    with patch.object(
        ent._dynamodb, "get_user_profile", AsyncMock(return_value=profile)
    ):
        with pytest.raises(HTTPException) as exc:
            await ent.require_echo_vault_access(req, {"id": "u1"})
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_guard_gates_upload_url_with_unparseable_body_fail_closed():
    # Malformed/missing body on upload-url → treat as gated, not exempt.
    req = _req("POST", path="/api/echoes/upload-url", body=None)
    profile = SimpleNamespace(subscription_tier="free")
    with patch.object(
        ent._dynamodb, "get_user_profile", AsyncMock(return_value=profile)
    ):
        with pytest.raises(HTTPException) as exc:
            await ent.require_echo_vault_access(req, {"id": "u1"})
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_enforce_upload_quota_raises_when_over():
    with patch.object(
        ent._quota,
        "can_upload",
        AsyncMock(
            return_value={
                "can_upload": False,
                "reason": "quota_exceeded",
                "message": "full",
            }
        ),
    ):
        with pytest.raises(HTTPException) as exc:
            await ent.enforce_upload_quota("u1")
    assert exc.value.status_code == 507
    # isinstance narrows HTTPException.detail (typed str) for mypy. Pre-existing
    # error in this file; fixed here since the hook now checks it.
    assert isinstance(exc.value.detail, dict)
    assert exc.value.detail["code"] == "quota_exceeded"


@pytest.mark.asyncio
async def test_enforce_upload_quota_passes_when_ok():
    with patch.object(
        ent._quota, "can_upload", AsyncMock(return_value={"can_upload": True})
    ):
        await ent.enforce_upload_quota("u1")  # must not raise


# --------------------------------------------------------------- end-to-end
# Prove the guard's body-peek coexists with the route's own body parsing:
# reading request.json() in the dependency must NOT consume the stream (Starlette
# caches it), so UploadUrlRequest still parses. Uses the REAL guard (not the
# conftest bypass) via a mini app.
@pytest.fixture()
def real_guard_client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from src.app.api import echo_routes
    from src.app.core.error_handlers import setup_error_handlers
    from src.app.core.security import get_current_user

    app = FastAPI()
    app.include_router(echo_routes.router, prefix="/api")
    # Match production serialization so the 403 body carries error.code, the
    # exact shape the client's base.ts checks for.
    setup_error_handlers(app)

    async def _user():
        return {"id": "u1", "email": "u1@example.com"}

    app.dependency_overrides[get_current_user] = _user
    with TestClient(app) as c:
        yield c


def test_e2e_profile_upload_bypasses_guard_and_route_parses(real_guard_client):
    # Unentitled user: an account-level (profile) upload succeeds AND the route
    # body still parses after the guard peeked at it.
    free = SimpleNamespace(subscription_tier="free", trial_expires_at=None)
    with (
        patch.object(ent._dynamodb, "get_user_profile", AsyncMock(return_value=free)),
        patch.object(
            ent._quota, "can_upload", AsyncMock(return_value={"can_upload": True})
        ),
        patch.object(
            real_guard_client_module_echo_service(),
            "generate_upload_url",
            AsyncMock(return_value={"upload_url": "https://s3/put", "key": "k"}),
        ),
    ):
        r = real_guard_client.post(
            "/api/echoes/upload-url",
            json={"file_type": "image/jpeg", "upload_type": "profile"},
        )
    assert r.status_code == 200, r.text
    assert r.json()["success"] is True


def test_e2e_echo_upload_blocked_for_unentitled(real_guard_client):
    free = SimpleNamespace(subscription_tier="free", trial_expires_at=None)
    with patch.object(ent._dynamodb, "get_user_profile", AsyncMock(return_value=free)):
        r = real_guard_client.post(
            "/api/echoes/upload-url",
            json={"file_type": "image/jpeg", "upload_type": "echo"},
        )
    assert r.status_code == 403, r.text
    assert ent.SUBSCRIPTION_REQUIRED_MESSAGE in r.text


def real_guard_client_module_echo_service():
    """The module-level echo_service singleton the route calls."""
    from src.app.api import echo_routes

    return echo_routes.echo_service


# ── Paid-subscription expiry gate (fail-open) ───────────────────────────────


def _paid_profile(sub_id="sub-1"):
    return SimpleNamespace(
        subscription_tier="core",
        subscription_status="active",
        trial_expires_at=None,
        primary_subscription_id=sub_id,
        user_id="u1",
    )


@pytest.mark.asyncio
async def test_guard_blocks_paid_tier_when_subscription_expired():
    """A paid user whose subscription expiry is in the PAST is denied mutations
    even if a missed/late EXPIRED webhook left the profile tier at 'core'."""
    profile = _paid_profile()
    with (
        patch.object(
            ent._dynamodb, "get_user_profile", AsyncMock(return_value=profile)
        ),
        patch.object(
            ent._dynamodb,
            "query_items",
            AsyncMock(
                return_value=[
                    {
                        "subscription_id": "sub-1",
                        "expiry_date": _iso(timedelta(days=-1)),
                    }
                ]
            ),
        ),
    ):
        with pytest.raises(HTTPException) as exc:
            await ent.require_echo_vault_access(_req("POST"), {"id": "u1"})
    assert exc.value.status_code == 403
    # Body shape is covered by TestSubscriptionRequiredDetailShape; here we
    # only need to confirm it is the ENTITLEMENT 403 and not some other 403.
    assert ent.SUBSCRIPTION_REQUIRED_MESSAGE in str(exc.value.detail)


@pytest.mark.asyncio
async def test_guard_allows_active_autorenew_despite_stale_past_expiry():
    """An actively-renewing subscription must NOT be paywalled when its stored
    ``expiry_date`` is stale (in the past).

    Regression: a subscription record that still reads ``status=active`` +
    ``auto_renew_enabled=True`` but whose ``expiry_date`` was never advanced past
    the first period (a single-transaction lookup reporting the original period)
    used to be treated as a proven lapse → 403 on a genuinely-active subscriber.
    """
    profile = _paid_profile()
    with (
        patch.object(
            ent._dynamodb, "get_user_profile", AsyncMock(return_value=profile)
        ),
        patch.object(
            ent._dynamodb,
            "query_items",
            AsyncMock(
                return_value=[
                    {
                        "subscription_id": "sub-1",
                        "status": "active",
                        "auto_renew_enabled": True,
                        "expiry_date": _iso(timedelta(days=-40)),  # stale
                    }
                ]
            ),
        ),
    ):
        result = await ent.require_echo_vault_access(_req("POST"), {"id": "u1"})
    assert result == {"id": "u1"}


@pytest.mark.asyncio
async def test_guard_blocks_cancelled_sub_past_expiry():
    """A cancelled (auto_renew off) sub past its expiry is still a proven lapse."""
    profile = _paid_profile()
    with (
        patch.object(
            ent._dynamodb, "get_user_profile", AsyncMock(return_value=profile)
        ),
        patch.object(
            ent._dynamodb,
            "query_items",
            AsyncMock(
                return_value=[
                    {
                        "subscription_id": "sub-1",
                        "status": "active",
                        "auto_renew_enabled": False,  # user cancelled
                        "expiry_date": _iso(timedelta(days=-1)),
                    }
                ]
            ),
        ),
    ):
        with pytest.raises(HTTPException) as exc:
            await ent.require_echo_vault_access(_req("POST"), {"id": "u1"})
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_guard_allows_paid_tier_when_subscription_current():
    profile = _paid_profile()
    with (
        patch.object(
            ent._dynamodb, "get_user_profile", AsyncMock(return_value=profile)
        ),
        patch.object(
            ent._dynamodb,
            "get_item",
            AsyncMock(return_value={"expiry_date": _iso(timedelta(days=20))}),
        ),
    ):
        result = await ent.require_echo_vault_access(_req("POST"), {"id": "u1"})
    assert result == {"id": "u1"}


@pytest.mark.asyncio
async def test_guard_fails_open_when_subscription_record_missing():
    """No record / unpopulated expiry → allow (never lock out a real
    subscriber over a transient read or a missing field)."""
    profile = _paid_profile()
    with (
        patch.object(
            ent._dynamodb, "get_user_profile", AsyncMock(return_value=profile)
        ),
        patch.object(ent._dynamodb, "get_item", AsyncMock(return_value=None)),
    ):
        result = await ent.require_echo_vault_access(_req("POST"), {"id": "u1"})
    assert result == {"id": "u1"}


@pytest.mark.asyncio
async def test_guard_fails_open_when_subscription_read_errors():
    profile = _paid_profile()
    with (
        patch.object(
            ent._dynamodb, "get_user_profile", AsyncMock(return_value=profile)
        ),
        patch.object(
            ent._dynamodb, "get_item", AsyncMock(side_effect=Exception("dynamo down"))
        ),
    ):
        result = await ent.require_echo_vault_access(_req("POST"), {"id": "u1"})
    assert result == {"id": "u1"}


# ── Temporary client-crash mitigation (2026-10-11) ───────────────────────────
#
# Shipped clients (<= 1.0.1) crash when the entitlement 403 carries the
# machine-readable `code`: BaseApiService emits `subscriptionRequired` (which
# navigates to the paywall) while the calling screen ALSO fires its own
# Alert — presenting an alert from a screen mid-transition is a hard crash on
# iOS, and it is deterministic for every unentitled user.
#
# So the default response shape is now a plain string. These tests pin BOTH
# modes, so the revert (ECHO_VAULT_EMIT_SUBSCRIPTION_CODE=true) is covered and
# cannot regress silently.


def _free_profile():
    return SimpleNamespace(subscription_tier="free", trial_expires_at=None)


class TestSubscriptionRequiredDetailShape:
    def test_defaults_to_emitting_no_machine_readable_code(self):
        # The crash mitigation. If this flips to True by default, shipped
        # clients start crashing again.
        assert ent.EMIT_SUBSCRIPTION_CODE is False

    def test_default_detail_is_a_plain_string(self):
        detail = ent.subscription_required_detail()

        assert isinstance(detail, str)

    def test_default_detail_carries_the_human_readable_message(self):
        # It reaches the user in an Alert, so it has to read as guidance.
        detail = ent.subscription_required_detail()

        assert detail == ent.SUBSCRIPTION_REQUIRED_MESSAGE
        assert "trial or subscription" in detail

    def test_default_detail_contains_no_code_token(self):
        # The client matches on the literal string too (`error === 'subscription_required'`),
        # not just `error.code` — so the token must not appear at all.
        assert "subscription_required" not in ent.subscription_required_detail()

    def test_flag_on_restores_the_machine_readable_code(self):
        # Since 2026-11-01 the flag alone is not enough: the client must also
        # identify as a build that survives the code (see
        # test_subscription_code_version_gate.py). A request with no version
        # header is treated as old and still gets the plain string.
        with patch.object(ent, "EMIT_SUBSCRIPTION_CODE", True):
            detail = ent.subscription_required_detail(
                SimpleNamespace(headers={"x-app-version": "1.1.0"})
            )

        assert isinstance(detail, dict)
        assert detail["code"] == "subscription_required"
        assert detail["message"] == ent.SUBSCRIPTION_REQUIRED_MESSAGE

    def test_the_flag_is_read_at_raise_time_not_import_time(self):
        # Otherwise toggling the Lambda env var would need a code deploy
        # rather than just a cold start.
        new_client = SimpleNamespace(headers={"x-app-version": "1.1.0"})
        before = ent.subscription_required_detail(new_client)
        with patch.object(ent, "EMIT_SUBSCRIPTION_CODE", True):
            during = ent.subscription_required_detail(new_client)
        after = ent.subscription_required_detail(new_client)

        assert isinstance(before, str)
        assert isinstance(during, dict)
        assert isinstance(after, str)


class TestGuardStillBlocksUnentitled:
    """The mitigation changes the BODY only — never who gets blocked."""

    @pytest.mark.asyncio
    async def test_still_raises_403_for_a_free_tier(self):
        with patch.object(
            ent._dynamodb, "get_user_profile", AsyncMock(return_value=_free_profile())
        ):
            with pytest.raises(HTTPException) as exc:
                await ent.require_echo_vault_access(_req("POST"), {"id": "u1"})

        assert exc.value.status_code == 403

    @pytest.mark.asyncio
    async def test_the_403_body_is_the_plain_message(self):
        with patch.object(
            ent._dynamodb, "get_user_profile", AsyncMock(return_value=_free_profile())
        ):
            with pytest.raises(HTTPException) as exc:
                await ent.require_echo_vault_access(_req("POST"), {"id": "u1"})

        assert exc.value.detail == ent.SUBSCRIPTION_REQUIRED_MESSAGE

    @pytest.mark.asyncio
    async def test_reads_are_still_open(self):
        # An expired user must keep seeing their existing vault.
        result = await ent.require_echo_vault_access(_req("GET"), {"id": "u1"})

        assert result == {"id": "u1"}


def test_e2e_403_body_has_no_code_by_default(real_guard_client):
    """What the shipped client actually receives — the crash-avoiding shape."""
    with patch.object(
        ent._dynamodb, "get_user_profile", AsyncMock(return_value=_free_profile())
    ):
        r = real_guard_client.post(
            "/api/echoes/upload-url",
            json={"file_type": "image/jpeg", "upload_type": "echo"},
        )

    assert r.status_code == 403, r.text
    body = r.json()
    # `error` must be a STRING, not an object. An object would both re-trigger
    # the crash AND render as "[object Object]" in the client's Alert, because
    # the screen passes response.error straight to Alert.alert.
    assert isinstance(body["error"], str)
    assert "subscription_required" not in r.text


def test_e2e_403_body_restores_the_code_when_flag_on(real_guard_client):
    """The revert path: flipping the env var brings the code back over HTTP."""
    with (
        patch.object(ent, "EMIT_SUBSCRIPTION_CODE", True),
        patch.object(
            ent._dynamodb, "get_user_profile", AsyncMock(return_value=_free_profile())
        ),
    ):
        r = real_guard_client.post(
            "/api/echoes/upload-url",
            json={"file_type": "image/jpeg", "upload_type": "echo"},
            headers={"X-App-Version": "1.1.0"},
        )

    assert r.status_code == 403, r.text
    assert r.json()["error"]["code"] == "subscription_required"
    assert r.json()["error"]["message"] == ent.SUBSCRIPTION_REQUIRED_MESSAGE


# ── is_entitled: the same rule as the guard, as a plain predicate ────────────
# (Mirror Pledge eligibility; it must never surface "subscription_required".)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tier,trial_delta,expected",
    [
        ("trial", timedelta(days=3), True),
        ("trial", timedelta(days=-1), False),
        ("core", None, True),
        ("core_plus", None, True),
        ("free", None, False),
        (None, None, False),
    ],
)
async def test_is_entitled_by_tier(tier, trial_delta, expected):
    profile = SimpleNamespace(
        user_id="u1",
        subscription_tier=tier,
        trial_expires_at=_iso(trial_delta) if trial_delta is not None else None,
        primary_subscription_id=None,
    )
    with patch.object(
        ent._dynamodb, "get_user_profile", AsyncMock(return_value=profile)
    ):
        assert await ent.is_entitled("u1") is expected


@pytest.mark.asyncio
async def test_is_entitled_false_without_a_profile():
    with patch.object(ent._dynamodb, "get_user_profile", AsyncMock(return_value=None)):
        assert await ent.is_entitled("u1") is False


@pytest.mark.asyncio
async def test_is_entitled_false_for_a_proven_lapsed_paid_subscription():
    with (
        patch.object(
            ent._dynamodb, "get_user_profile", AsyncMock(return_value=_paid_profile())
        ),
        patch.object(
            ent._dynamodb,
            "query_items",
            AsyncMock(
                return_value=[
                    {
                        "subscription_id": "sub-1",
                        "status": "expired",
                        "auto_renew_enabled": False,
                        "expiry_date": _iso(timedelta(days=-1)),
                    }
                ]
            ),
        ),
    ):
        assert await ent.is_entitled("u1") is False


@pytest.mark.asyncio
async def test_is_entitled_true_for_a_current_paid_subscription():
    with (
        patch.object(
            ent._dynamodb, "get_user_profile", AsyncMock(return_value=_paid_profile())
        ),
        patch.object(
            ent._dynamodb,
            "query_items",
            AsyncMock(
                return_value=[
                    {
                        "subscription_id": "sub-1",
                        "status": "active",
                        "auto_renew_enabled": True,
                        "expiry_date": _iso(timedelta(days=20)),
                    }
                ]
            ),
        ),
    ):
        assert await ent.is_entitled("u1") is True


# ── is_paid_member: Mirror Pledge voting (pledge-1.1) ────────────────────────
# Voting is for ACTIVE PAID members only. Unlike is_entitled (Echo Vault),
# a trial — our in-app trial or a StoreKit intro/free-trial period — is not
# eligible, and neither is a lapsed paid subscription.


def _member(tier="core", status="active", trial_delta=None):
    return SimpleNamespace(
        user_id="u1",
        subscription_tier=tier,
        subscription_status=status,
        trial_expires_at=_iso(trial_delta) if trial_delta is not None else None,
        primary_subscription_id="sub-1",
    )


def _sub(
    sub_id="sub-1",
    status="active",
    auto_renew=True,
    expiry_delta=timedelta(days=20),
    in_trial=False,
    sub_type="core",
):
    item = {
        "subscription_id": sub_id,
        "subscription_type": sub_type,
        "status": status,
        "auto_renew_enabled": auto_renew,
        "is_in_trial": in_trial,
    }
    if expiry_delta is not None:
        item["expiry_date"] = _iso(expiry_delta)
    return item


async def _paid(profile, subs=None, query_error=None) -> bool:
    query = AsyncMock(return_value=subs or [], side_effect=query_error)
    with (
        patch.object(
            ent._dynamodb, "get_user_profile", AsyncMock(return_value=profile)
        ),
        patch.object(ent._dynamodb, "query_items", query),
    ):
        return await ent.is_paid_member("u1")


@pytest.mark.asyncio
@pytest.mark.parametrize("tier", ["core", "core_plus"])
async def test_paid_member_with_a_current_subscription(tier):
    assert await _paid(_member(tier=tier), [_sub()]) is True


@pytest.mark.asyncio
async def test_in_app_trial_is_not_a_paid_member():
    profile = _member(tier="trial", status="trial", trial_delta=timedelta(days=3))
    assert await _paid(profile, [_sub()]) is False
    # ...even though Echo Vault still lets them in.
    with patch.object(
        ent._dynamodb, "get_user_profile", AsyncMock(return_value=profile)
    ):
        assert await ent.is_entitled("u1") is True


@pytest.mark.asyncio
async def test_trial_with_storage_add_on_is_not_a_paid_member():
    # recompute_entitlement: trial + add-on reads core_plus; status says trial.
    profile = _member(tier="core_plus", status="trial", trial_delta=timedelta(days=3))
    assert await _paid(profile, [_sub()]) is False


@pytest.mark.asyncio
async def test_storekit_intro_trial_is_not_a_paid_member():
    # A live record still in its introductory/free-trial period.
    assert await _paid(_member(), [_sub(in_trial=True)]) is False


@pytest.mark.asyncio
async def test_converted_trial_is_a_paid_member():
    subs = [
        _sub(
            "old",
            in_trial=True,
            expiry_delta=timedelta(days=-30),
            auto_renew=False,
            status="expired",
        ),
        _sub("new"),
    ]
    assert await _paid(_member(), subs) is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tier,status",
    [
        ("free", "expired"),
        ("free", "none"),
        (None, None),
        ("core", "expired"),
        ("core", "trial_expired"),
    ],
)
async def test_non_paid_profiles(tier, status):
    assert await _paid(_member(tier=tier, status=status), [_sub()]) is False


@pytest.mark.asyncio
async def test_no_profile_is_not_a_paid_member():
    assert await _paid(None) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["expired", "cancelled", "refunded"])
async def test_lapsed_paid_subscription_is_not_a_paid_member(status):
    subs = [_sub(status=status, auto_renew=False, expiry_delta=timedelta(days=-1))]
    assert await _paid(_member(), subs) is False


@pytest.mark.asyncio
async def test_active_autorenew_with_stale_expiry_is_a_paid_member():
    # A late renewal webhook is not a lapse (the Echo Vault rule).
    subs = [_sub(expiry_delta=timedelta(days=-3))]
    assert await _paid(_member(), subs) is True


@pytest.mark.asyncio
async def test_storage_add_on_alone_does_not_make_a_paid_member_live():
    subs = [
        _sub(
            "core-1",
            status="expired",
            auto_renew=False,
            expiry_delta=timedelta(days=-1),
        ),
        _sub("storage-1", sub_type="storage"),
    ]
    assert await _paid(_member(tier="core_plus"), subs) is False


@pytest.mark.asyncio
async def test_paid_member_trusts_the_profile_without_subscription_records():
    assert await _paid(_member(), []) is True


@pytest.mark.asyncio
async def test_paid_member_trusts_the_profile_when_expiry_is_unknown():
    subs = [_sub(auto_renew=False, expiry_delta=None)]
    assert await _paid(_member(), subs) is True


@pytest.mark.asyncio
async def test_paid_member_fails_open_on_a_subscription_read_error():
    assert await _paid(_member(), query_error=RuntimeError("ddb down")) is True
