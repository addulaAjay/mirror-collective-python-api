"""Delivery guarantees of a recipient email edit (PATCH /api/recipients/{id}).

The user-facing rule: after the owner changes a recipient's email, echoes that
have not been delivered yet go to the NEW address (and its account), while
echoes that were already delivered stay with the person they were delivered
to. In-app access to a delivered echo (the received inbox and ``get_echo``)
is granted through the recipient row's ``recipient_user_id``, so these tests
drive the real service against an in-memory DynamoDB and check access from
both accounts, not just the persisted row.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, Optional
from unittest.mock import AsyncMock, patch

import pytest

from src.app.models.echo import Echo, EchoStatus, Recipient
from src.app.services.echo_service import EchoService
from tests._fakes.fake_dynamodb import FakeAioSession, FakeTable

pytestmark = pytest.mark.asyncio

OWNER = "u-owner"
OLD_EMAIL = "old.person@email.com"
NEW_EMAIL = "new.person@email.com"
OLD_ACCOUNT = "acct-old"
NEW_ACCOUNT = "acct-new"
ACCOUNTS = {OLD_EMAIL: OLD_ACCOUNT, NEW_EMAIL: NEW_ACCOUNT}


def _recipients_table() -> FakeTable:
    return FakeTable(
        primary_key=["recipient_id"],
        indexes={
            "email-index": ["email"],
            "recipient-user-id-index": ["recipient_user_id"],
            "user-recipients-index": ["user_id"],
        },
    )


def _echoes_table() -> FakeTable:
    return FakeTable(
        primary_key=["echo_id"],
        indexes={
            "recipient-echoes-index": ["recipient_id"],
            "user-echoes-index": ["user_id"],
        },
    )


class World:
    """An EchoService wired to fake tables plus the outbound-email spy."""

    def __init__(self) -> None:
        self.service = EchoService()
        self.recipients = _recipients_table()
        self.echoes = _echoes_table()
        self.service.session = FakeAioSession(
            {
                self.service.recipients_table: self.recipients,
                self.service.echoes_table: self.echoes,
            }
        )
        self.send_email = AsyncMock(return_value=True)

    async def seed_recipient(self, **overrides: Any) -> Recipient:
        fields: Dict[str, Any] = dict(
            recipient_id="r-1",
            user_id=OWNER,
            name="Old Person",
            email=OLD_EMAIL,
            recipient_user_id=OLD_ACCOUNT,
            relationship="Friend",
            created_at="2026-01-01T00:00:00Z",
        )
        fields.update(overrides)
        recipient = Recipient(**fields)
        await self.recipients.put_item(Item=recipient.to_dynamodb_item())
        return recipient

    async def seed_echo(
        self,
        echo_id: str,
        status: EchoStatus,
        recipient_id: str = "r-1",
        guardian_id: Optional[str] = None,
    ) -> None:
        echo = Echo(
            echo_id=echo_id,
            user_id=OWNER,
            title=echo_id,
            category="Love",
            recipient_id=recipient_id,
            guardian_id=guardian_id,
            status=status,
        )
        await self.echoes.put_item(Item=echo.to_dynamodb_item())

    async def echo_row(self, echo_id: str) -> Dict[str, Any]:
        return (await self.echoes.get_item(Key={"echo_id": echo_id}))["Item"]

    async def inbox_ids(self, account: str) -> set:
        echoes, _ = await self.service.get_received_echoes(account)
        return {e.echo_id for e in echoes}


@pytest.fixture
def world():
    w = World()

    async def lookup(email: str):
        account = ACCOUNTS.get(email)
        return SimpleNamespace(user_id=account) if account else None

    async def identity(value, *_a, **_k):
        return value

    service = w.service
    with (
        patch.object(service.dynamodb_service, "get_user_by_email", lookup),
        patch.object(service, "_sign_media_url", identity),
        patch.object(service, "_sign_profile_url", identity),
        patch.object(service, "_sign_poster_urls_for_echoes", AsyncMock()),
        patch.object(service, "build_email_media_fields", AsyncMock(return_value={})),
        patch.object(service, "_resolve_sender_name", AsyncMock(return_value="Me")),
        patch.object(service, "push_echo_received", AsyncMock()),
        patch(
            "src.app.services.echo_service.email_service.send_echo_notification",
            w.send_email,
        ),
    ):
        yield w


# ---------------------------------------------------------------------------
# Delivered echoes stay with the account they were delivered to
# ---------------------------------------------------------------------------


async def test_delivered_echo_stays_with_original_account_after_email_change(world):
    await world.seed_recipient()
    await world.seed_echo("e-delivered", EchoStatus.RELEASED)

    assert "e-delivered" in await world.inbox_ids(OLD_ACCOUNT)

    updated = await world.service.update_recipient("r-1", OWNER, email=NEW_EMAIL)
    assert updated is not None and updated.email == NEW_EMAIL

    # Old account keeps the delivered echo, in the inbox and by direct read.
    assert "e-delivered" in await world.inbox_ids(OLD_ACCOUNT)
    assert await world.service.get_echo("e-delivered", OLD_ACCOUNT) is not None

    # The new address's account never gains access to it.
    assert "e-delivered" not in await world.inbox_ids(NEW_ACCOUNT)
    assert await world.service.get_echo("e-delivered", NEW_ACCOUNT) is None

    # Share links stay bound to the original recipient_id.
    assert (await world.echo_row("e-delivered"))["recipient_id"] == "r-1"


async def test_delivered_echo_hidden_from_new_account_even_if_it_already_existed(
    world,
):
    """A typo'd address that happens to belong to someone else must not
    expose anything that was already delivered."""
    await world.seed_recipient()
    await world.seed_echo("e-1", EchoStatus.RELEASED)
    await world.seed_echo("e-2", EchoStatus.RELEASED)

    await world.service.update_recipient("r-1", OWNER, email=NEW_EMAIL)

    assert await world.inbox_ids(NEW_ACCOUNT) == set()
    assert await world.inbox_ids(OLD_ACCOUNT) == {"e-1", "e-2"}


# ---------------------------------------------------------------------------
# Undelivered echoes follow the new address and account
# ---------------------------------------------------------------------------


async def test_echo_released_after_email_change_goes_to_new_address(world):
    await world.seed_recipient()
    await world.seed_echo("e-delivered", EchoStatus.RELEASED)
    await world.seed_echo("e-draft", EchoStatus.DRAFT)

    updated = await world.service.update_recipient("r-1", OWNER, email=NEW_EMAIL)
    assert updated is not None

    await world.service.release_echo("e-draft", OWNER)

    world.send_email.assert_awaited_once()
    assert world.send_email.await_args.kwargs["recipient_email"] == NEW_EMAIL
    assert world.send_email.await_args.kwargs["is_registered"] is True

    assert "e-draft" in await world.inbox_ids(NEW_ACCOUNT)
    assert await world.service.get_echo("e-draft", NEW_ACCOUNT) is not None
    assert "e-draft" not in await world.inbox_ids(OLD_ACCOUNT)
    assert await world.service.get_echo("e-draft", OLD_ACCOUNT) is None


async def test_locked_and_draft_echoes_move_to_the_edited_recipient(world):
    await world.seed_recipient()
    await world.seed_echo("e-delivered", EchoStatus.RELEASED)
    await world.seed_echo("e-draft", EchoStatus.DRAFT)
    await world.seed_echo("e-locked", EchoStatus.LOCKED, guardian_id="g-1")

    updated = await world.service.update_recipient("r-1", OWNER, email=NEW_EMAIL)
    assert updated is not None

    assert (await world.echo_row("e-draft"))["recipient_id"] == updated.recipient_id
    assert (await world.echo_row("e-locked"))["recipient_id"] == updated.recipient_id
    assert (await world.echo_row("e-delivered"))["recipient_id"] == "r-1"


async def test_owner_sees_one_recipient_with_the_new_details(world):
    await world.seed_recipient()
    await world.seed_echo("e-delivered", EchoStatus.RELEASED)

    updated = await world.service.update_recipient(
        "r-1", OWNER, email=NEW_EMAIL, name="New Person"
    )
    assert updated is not None

    listed, _ = await world.service.get_user_recipients(OWNER)
    assert [(r.recipient_id, r.email, r.name) for r in listed] == [
        (updated.recipient_id, NEW_EMAIL, "New Person")
    ]
    assert updated.relationship == "Friend"
    assert updated.recipient_user_id == NEW_ACCOUNT


async def test_without_delivered_echoes_the_row_is_edited_in_place(world):
    await world.seed_recipient()
    await world.seed_echo("e-draft", EchoStatus.DRAFT)

    updated = await world.service.update_recipient("r-1", OWNER, email=NEW_EMAIL)
    assert updated is not None
    assert updated.recipient_id == "r-1"

    row = (await world.recipients.get_item(Key={"recipient_id": "r-1"}))["Item"]
    assert row["email"] == NEW_EMAIL
    assert row["recipient_user_id"] == NEW_ACCOUNT
    assert (await world.echo_row("e-draft"))["recipient_id"] == "r-1"


async def test_name_only_edit_with_delivered_echoes_stays_in_place(world):
    await world.seed_recipient()
    await world.seed_echo("e-delivered", EchoStatus.RELEASED)

    updated = await world.service.update_recipient("r-1", OWNER, name="Renamed")
    assert updated is not None and updated.recipient_id == "r-1"
    assert "e-delivered" in await world.inbox_ids(OLD_ACCOUNT)


# ---------------------------------------------------------------------------
# The retired row is history only
# ---------------------------------------------------------------------------


async def test_retired_row_cannot_be_edited_or_deleted(world):
    await world.seed_recipient()
    await world.seed_echo("e-delivered", EchoStatus.RELEASED)
    await world.service.update_recipient("r-1", OWNER, email=NEW_EMAIL)

    assert await world.service.update_recipient("r-1", OWNER, name="X") is None
    assert await world.service.delete_recipient("r-1", OWNER) is False


async def test_old_address_can_be_added_again_after_the_change(world):
    await world.seed_recipient()
    await world.seed_echo("e-delivered", EchoStatus.RELEASED)
    await world.service.update_recipient("r-1", OWNER, email=NEW_EMAIL)

    readded = await world.service.create_recipient(
        OWNER, {"name": "Old Person", "email": OLD_EMAIL}
    )
    assert readded.recipient_id != "r-1"

    listed, _ = await world.service.get_user_recipients(OWNER)
    assert {r.email for r in listed} == {NEW_EMAIL, OLD_EMAIL}


async def test_new_echo_for_a_stale_recipient_id_goes_to_the_current_row(world):
    """A client still holding the pre-edit id must not address the old person."""
    await world.seed_recipient()
    await world.seed_echo("e-delivered", EchoStatus.RELEASED)
    updated = await world.service.update_recipient("r-1", OWNER, email=NEW_EMAIL)
    assert updated is not None

    created = await world.service.create_echo(
        OWNER,
        {
            "title": "later",
            "category": "Love",
            "recipient_id": "r-1",
            "release_date": "2999-01-01T00:00:00Z",
        },
    )
    assert created.recipient_id == updated.recipient_id


async def test_updating_an_echo_to_a_stale_recipient_id_uses_the_current_row(world):
    await world.seed_recipient()
    await world.seed_echo("e-delivered", EchoStatus.RELEASED)
    await world.seed_recipient(
        recipient_id="r-other", email="other@email.com", recipient_user_id=None
    )
    await world.seed_echo("e-draft", EchoStatus.DRAFT, recipient_id="r-other")
    updated = await world.service.update_recipient("r-1", OWNER, email=NEW_EMAIL)
    assert updated is not None

    await world.service.update_echo("e-draft", OWNER, {"recipient_id": "r-1"})

    assert (await world.echo_row("e-draft"))["recipient_id"] == updated.recipient_id


async def test_echo_released_mid_edit_stays_with_the_old_row(world):
    """The move is conditional: an echo released between the read and the
    move was delivered to the old address and must not be re-addressed."""
    await world.seed_recipient()
    await world.seed_echo("e-raced", EchoStatus.RELEASED)
    stale_view = [{"echo_id": "e-raced", "recipient_id": "r-1", "status": "DRAFT"}]

    moved = await world.service._move_undelivered_echoes("r-1", "r-new", stale_view)

    assert moved == 0
    assert (await world.echo_row("e-raced"))["recipient_id"] == "r-1"
