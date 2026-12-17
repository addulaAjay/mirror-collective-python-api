"""Unit tests for EchoService.update_recipient (edit name / email / photo).

Echoes reference recipients by recipient_id and the address is resolved from
the recipient row at release time, so changing the row's email is what makes
scheduled / undelivered echoes go to the new address. The tests below pin the
row-level behaviour: validation, duplicate rule, account re-link, and that a
picture-only edit is unchanged.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.app.core.exceptions import ConflictError, InternalServerError, ValidationError
from src.app.models.echo import Recipient
from src.app.services.echo_service import EchoService

pytestmark = pytest.mark.asyncio

BUCKET = "echo-vault-media"
REGION = "us-east-1"


def _service() -> EchoService:
    service = EchoService()
    service.s3_bucket = BUCKET
    service.region = REGION
    return service


def _recipient(**overrides: Any) -> Recipient:
    base: Dict[str, Any] = dict(
        recipient_id="r-1",
        user_id="u-1",
        name="James",
        email="james@email.com",
        recipient_user_id="acct-james",
        relationship="Friend",
        motif="sun",
        profile_image_url=None,
    )
    base.update(overrides)
    return Recipient(**base)


def _install_ddb(service: EchoService, email_index_items=None):
    table = AsyncMock()
    table.put_item = AsyncMock(return_value=None)
    table.query = AsyncMock(return_value={"Items": email_index_items or []})
    dynamodb = AsyncMock()
    dynamodb.Table = AsyncMock(return_value=table)
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=dynamodb)
    ctx.__aexit__ = AsyncMock(return_value=None)
    return table, patch.object(service.session, "resource", return_value=ctx)


def _user_lookup(service: EchoService, result=None, side_effect=None):
    lookup = AsyncMock(return_value=result, side_effect=side_effect)
    return lookup, patch.object(service.dynamodb_service, "get_user_by_email", lookup)


async def test_updates_name_only_trimmed_email_untouched():
    service = _service()
    table, ddb = _install_ddb(service)
    lookup, lp = _user_lookup(service)
    with (
        patch.object(service, "get_recipient", AsyncMock(return_value=_recipient())),
        ddb,
        lp,
    ):
        result = await service.update_recipient("r-1", "u-1", name="  Jamie  ")
    assert result is not None

    persisted = table.put_item.await_args.kwargs["Item"]
    assert persisted["name"] == "Jamie"
    assert persisted["email"] == "james@email.com"
    assert persisted["recipient_user_id"] == "acct-james"  # link untouched
    assert persisted["relationship"] == "Friend"
    assert persisted["motif"] == "sun"
    assert result.name == "Jamie"
    lookup.assert_not_called()
    table.query.assert_not_called()  # no duplicate check without email change


async def test_email_change_normalises_and_relinks_to_new_account():
    service = _service()
    table, ddb = _install_ddb(service)
    _, lp = _user_lookup(service, result=SimpleNamespace(user_id="acct-new"))
    with (
        patch.object(service, "get_recipient", AsyncMock(return_value=_recipient())),
        ddb,
        lp,
    ):
        result = await service.update_recipient(
            "r-1", "u-1", email="  New.Address@Email.com "
        )
    assert result is not None

    persisted = table.put_item.await_args.kwargs["Item"]
    assert persisted["email"] == "new.address@email.com"
    assert persisted["recipient_user_id"] == "acct-new"
    assert persisted["recipient_id"] == "r-1"  # same row: echoes follow it
    assert result.email == "new.address@email.com"


async def test_email_change_to_unregistered_address_clears_link():
    service = _service()
    table, ddb = _install_ddb(service)
    _, lp = _user_lookup(service, result=None)
    with (
        patch.object(service, "get_recipient", AsyncMock(return_value=_recipient())),
        ddb,
        lp,
    ):
        await service.update_recipient("r-1", "u-1", email="nobody@email.com")

    persisted = table.put_item.await_args.kwargs["Item"]
    assert persisted["email"] == "nobody@email.com"
    assert "recipient_user_id" not in persisted


async def test_email_change_fails_closed_when_account_lookup_errors():
    service = _service()
    table, ddb = _install_ddb(service)
    _, lp = _user_lookup(service, side_effect=RuntimeError("ddb down"))
    with (
        patch.object(service, "get_recipient", AsyncMock(return_value=_recipient())),
        ddb,
        lp,
    ):
        with pytest.raises(InternalServerError):
            await service.update_recipient("r-1", "u-1", email="new@email.com")
    table.put_item.assert_not_called()


async def test_same_email_different_case_is_not_a_change():
    service = _service()
    table, ddb = _install_ddb(service)
    lookup, lp = _user_lookup(service)
    with (
        patch.object(service, "get_recipient", AsyncMock(return_value=_recipient())),
        ddb,
        lp,
    ):
        await service.update_recipient("r-1", "u-1", email="JAMES@email.com")

    persisted = table.put_item.await_args.kwargs["Item"]
    assert persisted["email"] == "james@email.com"
    assert persisted["recipient_user_id"] == "acct-james"
    lookup.assert_not_called()


async def test_duplicate_email_for_same_user_raises_conflict():
    service = _service()
    other = _recipient(recipient_id="r-2", email="taken@email.com").to_dynamodb_item()
    table, ddb = _install_ddb(service, email_index_items=[other])
    _, lp = _user_lookup(service)
    with (
        patch.object(service, "get_recipient", AsyncMock(return_value=_recipient())),
        ddb,
        lp,
    ):
        with pytest.raises(ConflictError):
            await service.update_recipient("r-1", "u-1", email="taken@email.com")
    table.put_item.assert_not_called()


async def test_duplicate_rule_ignores_deleted_and_other_users_rows():
    service = _service()
    deleted = _recipient(
        recipient_id="r-2", email="x@email.com", deleted_at="2026-01-01T00:00:00Z"
    ).to_dynamodb_item()
    other_user = _recipient(
        recipient_id="r-3", user_id="u-OTHER", email="x@email.com"
    ).to_dynamodb_item()
    table, ddb = _install_ddb(service, email_index_items=[deleted, other_user])
    _, lp = _user_lookup(service)
    with (
        patch.object(service, "get_recipient", AsyncMock(return_value=_recipient())),
        ddb,
        lp,
    ):
        await service.update_recipient("r-1", "u-1", email="x@email.com")
    assert table.put_item.await_args.kwargs["Item"]["email"] == "x@email.com"


@pytest.mark.parametrize("bad_name", ["", "   ", "x" * 101])
async def test_rejects_invalid_name(bad_name):
    service = _service()
    table, ddb = _install_ddb(service)
    with (
        patch.object(service, "get_recipient", AsyncMock(return_value=_recipient())),
        ddb,
    ):
        with pytest.raises(ValidationError):
            await service.update_recipient("r-1", "u-1", name=bad_name)
    table.put_item.assert_not_called()


async def test_requires_at_least_one_field():
    service = _service()
    with pytest.raises(ValidationError):
        await service.update_recipient("r-1", "u-1")


async def test_returns_none_when_not_owned_or_missing():
    service = _service()
    with patch.object(service, "get_recipient", AsyncMock(return_value=None)):
        assert await service.update_recipient("r-1", "u-1", name="Jamie") is None


async def test_combined_edit_updates_all_three():
    service = _service()
    table, ddb = _install_ddb(service)
    _, lp = _user_lookup(service, result=None)
    s3 = AsyncMock()
    s3.generate_presigned_url = AsyncMock(return_value="https://presigned.example/g")
    new_url = f"https://{BUCKET}.s3.{REGION}.amazonaws.com/profiles/u-1/new.jpg"
    with (
        patch.object(service, "get_recipient", AsyncMock(return_value=_recipient())),
        patch.object(service, "_get_s3_client", AsyncMock(return_value=s3)),
        ddb,
        lp,
    ):
        result = await service.update_recipient(
            "r-1",
            "u-1",
            name="Jamie",
            email="jamie@email.com",
            profile_image_url=new_url,
        )
    assert result is not None

    persisted = table.put_item.await_args.kwargs["Item"]
    assert persisted["name"] == "Jamie"
    assert persisted["email"] == "jamie@email.com"
    assert persisted["profile_image_url"] == new_url
    assert result.profile_image_url == "https://presigned.example/g"
