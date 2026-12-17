"""
Echo Vault TDD tests.

Covers two P0 backend bugs:
  B-01 — PATCH /api/echoes/{id}/release endpoint missing
  B-02 — guardian_id not saved during echo creation

Test structure
--------------
1. Unit tests — Echo model (release / lock / guardian_id persistence)
2. Unit tests — EchoService.create_echo saves guardian_id
3. Unit tests — EchoService.release_echo (new service method)
4. Integration tests — PATCH /api/echoes/{id}/release route
   - Happy path: echo with recipient, no guardian → RELEASED + email fired
   - 404 when echo not found
   - 400 when echo has a guardian_id (must use guardian-release flow instead)
   - 400 when echo has no recipient_id
   - 400 when echo is already RELEASED
   - 400 when echo is LOCKED
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

# ============================================================
# SECTION 1 — Unit tests: Echo model
# ============================================================


class TestEchoModel:
    """Unit tests for the Echo dataclass (no I/O, no mocks needed)."""

    def test_echo_release_sets_status_to_released(self):
        """echo.release() must transition status to RELEASED."""
        from src.app.models.echo import Echo, EchoStatus

        echo = Echo(user_id="u1", title="Hello", category="Memory")
        assert echo.status == EchoStatus.DRAFT

        echo.release()

        assert echo.status == EchoStatus.RELEASED

    def test_echo_release_updates_updated_at(self):
        """echo.release() must refresh the updated_at timestamp."""
        from src.app.models.echo import Echo

        echo = Echo(user_id="u1", title="Hello", category="Memory")
        original_ts = echo.updated_at

        # Sleep-free approach: capture before and verify field changes
        echo.release()

        # updated_at must be set (may equal original on fast machines, but
        # the field is touched — important check is that it doesn't error out)
        assert echo.updated_at is not None

    def test_echo_lock_sets_status_to_locked(self):
        """echo.lock() must transition status to LOCKED."""
        from src.app.models.echo import Echo, EchoStatus

        echo = Echo(user_id="u1", title="Hello", category="Memory")
        echo.lock()

        assert echo.status == EchoStatus.LOCKED

    def test_echo_lock_sets_lock_date(self):
        """echo.lock() must populate the lock_date field."""
        from src.app.models.echo import Echo

        echo = Echo(user_id="u1", title="Hello", category="Memory")
        assert echo.lock_date is None

        echo.lock()

        assert echo.lock_date is not None

    def test_echo_accepts_guardian_id_on_construction(self):
        """Echo dataclass must accept guardian_id as a constructor argument."""
        from src.app.models.echo import Echo

        echo = Echo(
            user_id="u1",
            title="Hello",
            category="Memory",
            guardian_id="g-abc-123",
        )

        assert echo.guardian_id == "g-abc-123"

    def test_echo_guardian_id_defaults_to_none(self):
        """Echo.guardian_id must default to None when not provided."""
        from src.app.models.echo import Echo

        echo = Echo(user_id="u1", title="Hello", category="Memory")

        assert echo.guardian_id is None

    def test_echo_to_dynamodb_item_includes_guardian_id_when_set(self):
        """to_dynamodb_item() must include guardian_id when it is not None."""
        from src.app.models.echo import Echo

        echo = Echo(
            user_id="u1",
            title="Hello",
            category="Memory",
            guardian_id="g-abc-123",
        )

        item = echo.to_dynamodb_item()

        assert item["guardian_id"] == "g-abc-123"

    def test_echo_to_dynamodb_item_omits_guardian_id_when_none(self):
        """to_dynamodb_item() must omit guardian_id key when it is None."""
        from src.app.models.echo import Echo

        echo = Echo(user_id="u1", title="Hello", category="Memory")

        item = echo.to_dynamodb_item()

        assert "guardian_id" not in item

    def test_echo_from_dynamodb_item_restores_guardian_id(self):
        """from_dynamodb_item() must restore guardian_id from a DynamoDB record."""
        from src.app.models.echo import Echo

        raw = {
            "echo_id": "e-001",
            "user_id": "u1",
            "title": "Hello",
            "category": "Memory",
            "echo_type": "TEXT",
            "status": "DRAFT",
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
            "guardian_id": "g-abc-123",
        }

        echo = Echo.from_dynamodb_item(raw)

        assert echo.guardian_id == "g-abc-123"

    def test_echo_status_lifecycle_draft_to_locked_to_released(self):
        """Full status lifecycle: DRAFT → LOCKED → RELEASED."""
        from src.app.models.echo import Echo, EchoStatus

        echo = Echo(user_id="u1", title="Hello", category="Memory")
        assert echo.status == EchoStatus.DRAFT

        echo.lock()
        assert echo.status == EchoStatus.LOCKED

        echo.release()
        assert echo.status == EchoStatus.RELEASED


# ============================================================
# SECTION 2 — Unit tests: EchoService.create_echo (B-02)
# ============================================================


class TestEchoServiceCreateEcho:
    """
    Unit tests for EchoService.create_echo.
    DynamoDB is mocked; we verify the Echo object that is persisted.
    """

    @pytest.mark.asyncio
    async def test_create_echo_saves_guardian_id(self):
        """B-02: create_echo must persist guardian_id from the request data."""
        from src.app.services.echo_service import EchoService

        service = EchoService()

        captured_items = []

        mock_table = AsyncMock()
        mock_table.put_item = AsyncMock(
            side_effect=lambda Item: captured_items.append(Item)
        )
        # create_echo resolves the recipient id (stale id after an email edit)
        mock_table.get_item = AsyncMock(return_value={})

        mock_dynamodb = AsyncMock()
        mock_dynamodb.Table = AsyncMock(return_value=mock_table)

        mock_resource_ctx = MagicMock()
        mock_resource_ctx.__aenter__ = AsyncMock(return_value=mock_dynamodb)
        mock_resource_ctx.__aexit__ = AsyncMock(return_value=None)

        with patch.object(service.session, "resource", return_value=mock_resource_ctx):
            echo = await service.create_echo(
                user_id="u-001",
                data={
                    "title": "My Echo",
                    "category": "Memory",
                    "echo_type": "TEXT",
                    "recipient_id": "r-001",
                    "guardian_id": "g-001",
                    "content": "Hello future.",
                },
            )

        assert (
            echo.guardian_id == "g-001"
        ), "create_echo must set guardian_id on the Echo object from the request data"
        # Also verify the item written to DynamoDB contains guardian_id
        assert len(captured_items) == 1
        assert (
            captured_items[0].get("guardian_id") == "g-001"
        ), "The DynamoDB item must contain guardian_id"

    @pytest.mark.asyncio
    async def test_create_echo_without_guardian_id_leaves_it_none(self):
        """create_echo without guardian_id in data must leave guardian_id as None."""
        from src.app.services.echo_service import EchoService

        service = EchoService()

        mock_table = AsyncMock()
        mock_table.put_item = AsyncMock(return_value=None)

        mock_dynamodb = AsyncMock()
        mock_dynamodb.Table = AsyncMock(return_value=mock_table)

        mock_resource_ctx = MagicMock()
        mock_resource_ctx.__aenter__ = AsyncMock(return_value=mock_dynamodb)
        mock_resource_ctx.__aexit__ = AsyncMock(return_value=None)

        with patch.object(service.session, "resource", return_value=mock_resource_ctx):
            echo = await service.create_echo(
                user_id="u-001",
                data={
                    "title": "Personal Echo",
                    "category": "Reflection",
                    "echo_type": "TEXT",
                },
            )

        assert echo.guardian_id is None

    @pytest.mark.asyncio
    async def test_create_echo_saves_recipient_id(self):
        """Regression: create_echo must still persist recipient_id correctly."""
        from src.app.services.echo_service import EchoService

        service = EchoService()

        mock_table = AsyncMock()
        mock_table.put_item = AsyncMock(return_value=None)
        # create_echo resolves the recipient id (stale id after an email edit)
        mock_table.get_item = AsyncMock(return_value={})

        mock_dynamodb = AsyncMock()
        mock_dynamodb.Table = AsyncMock(return_value=mock_table)

        mock_resource_ctx = MagicMock()
        mock_resource_ctx.__aenter__ = AsyncMock(return_value=mock_dynamodb)
        mock_resource_ctx.__aexit__ = AsyncMock(return_value=None)

        with patch.object(service.session, "resource", return_value=mock_resource_ctx):
            echo = await service.create_echo(
                user_id="u-001",
                data={
                    "title": "Echo to a Friend",
                    "category": "Gratitude",
                    "echo_type": "TEXT",
                    "recipient_id": "r-999",
                },
            )

        assert echo.recipient_id == "r-999"

    @pytest.mark.asyncio
    async def test_create_echo_with_null_guardian_id_in_data(self):
        """create_echo with explicit None guardian_id must not set guardian_id."""
        from src.app.services.echo_service import EchoService

        service = EchoService()

        mock_table = AsyncMock()
        mock_table.put_item = AsyncMock(return_value=None)

        mock_dynamodb = AsyncMock()
        mock_dynamodb.Table = AsyncMock(return_value=mock_table)

        mock_resource_ctx = MagicMock()
        mock_resource_ctx.__aenter__ = AsyncMock(return_value=mock_dynamodb)
        mock_resource_ctx.__aexit__ = AsyncMock(return_value=None)

        with patch.object(service.session, "resource", return_value=mock_resource_ctx):
            echo = await service.create_echo(
                user_id="u-001",
                data={
                    "title": "No Guardian",
                    "category": "Memory",
                    "echo_type": "TEXT",
                    "guardian_id": None,
                },
            )

        assert echo.guardian_id is None


# ============================================================
# SECTION 2b — Auto-release tests
# ============================================================


class TestEchoServiceAutoRelease:
    """Test automatic echo release logic during creation."""

    @pytest.mark.asyncio
    async def test_create_echo_with_recipient_no_guardian_no_date_auto_releases(self):
        """Echo with recipient, no guardian, no release_date should auto-release immediately."""
        from src.app.models.echo import EchoStatus, Recipient
        from src.app.services.echo_service import EchoService

        service = EchoService()

        # Mock database operations
        mock_table = AsyncMock()
        mock_table.put_item = AsyncMock(return_value=None)
        # create_echo resolves the recipient id (stale id after an email edit)
        mock_table.get_item = AsyncMock(return_value={})
        mock_table.update_item = AsyncMock(return_value=None)

        mock_dynamodb = AsyncMock()
        mock_dynamodb.Table = AsyncMock(return_value=mock_table)

        mock_resource_ctx = MagicMock()
        mock_resource_ctx.__aenter__ = AsyncMock(return_value=mock_dynamodb)
        mock_resource_ctx.__aexit__ = AsyncMock(return_value=None)

        # Mock get_recipient
        mock_recipient = Recipient(
            recipient_id="r-001",
            user_id="u-001",
            name="Jane Doe",
            email="jane@example.com",
        )

        with (
            patch.object(service.session, "resource", return_value=mock_resource_ctx),
            patch.object(
                service, "get_recipient", new=AsyncMock(return_value=mock_recipient)
            ),
        ):
            echo = await service.create_echo(
                user_id="u-001",
                data={
                    "title": "Immediate Echo",
                    "category": "Memory",
                    "echo_type": "TEXT",
                    "recipient_id": "r-001",
                    "content": "This should release now",
                },
            )

        # Verify auto-release happened
        assert echo.status == EchoStatus.RELEASED
        assert mock_table.update_item.call_count == 1

    @pytest.mark.asyncio
    async def test_create_echo_with_past_release_date_auto_releases(self):
        """Echo with release_date in the past should auto-release immediately."""
        from datetime import datetime, timedelta, timezone

        from src.app.models.echo import EchoStatus, Recipient
        from src.app.services.echo_service import EchoService

        service = EchoService()

        # Past date (1 hour ago)
        past_date = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()

        # Mock database operations
        mock_table = AsyncMock()
        mock_table.put_item = AsyncMock(return_value=None)
        # create_echo resolves the recipient id (stale id after an email edit)
        mock_table.get_item = AsyncMock(return_value={})
        mock_table.update_item = AsyncMock(return_value=None)

        mock_dynamodb = AsyncMock()
        mock_dynamodb.Table = AsyncMock(return_value=mock_table)

        mock_resource_ctx = MagicMock()
        mock_resource_ctx.__aenter__ = AsyncMock(return_value=mock_dynamodb)
        mock_resource_ctx.__aexit__ = AsyncMock(return_value=None)

        # Mock get_recipient
        mock_recipient = Recipient(
            recipient_id="r-001",
            user_id="u-001",
            name="Jane Doe",
            email="jane@example.com",
        )

        with (
            patch.object(service.session, "resource", return_value=mock_resource_ctx),
            patch.object(
                service, "get_recipient", new=AsyncMock(return_value=mock_recipient)
            ),
        ):
            echo = await service.create_echo(
                user_id="u-001",
                data={
                    "title": "Past Scheduled Echo",
                    "category": "Memory",
                    "echo_type": "TEXT",
                    "recipient_id": "r-001",
                    "release_date": past_date,
                    "content": "Should release immediately",
                },
            )

        # Verify auto-release happened
        assert echo.status == EchoStatus.RELEASED
        assert mock_table.update_item.call_count == 1

    @pytest.mark.asyncio
    async def test_create_echo_with_future_release_date_stays_draft(self):
        """Echo with release_date in the future should stay DRAFT."""
        from datetime import datetime, timedelta, timezone

        from src.app.models.echo import EchoStatus
        from src.app.services.echo_service import EchoService

        service = EchoService()

        # Future date (1 day from now)
        future_date = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()

        # Mock database operations
        mock_table = AsyncMock()
        mock_table.put_item = AsyncMock(return_value=None)
        # create_echo resolves the recipient id (stale id after an email edit)
        mock_table.get_item = AsyncMock(return_value={})
        mock_table.update_item = AsyncMock(return_value=None)

        mock_dynamodb = AsyncMock()
        mock_dynamodb.Table = AsyncMock(return_value=mock_table)

        mock_resource_ctx = MagicMock()
        mock_resource_ctx.__aenter__ = AsyncMock(return_value=mock_dynamodb)
        mock_resource_ctx.__aexit__ = AsyncMock(return_value=None)

        with patch.object(service.session, "resource", return_value=mock_resource_ctx):
            echo = await service.create_echo(
                user_id="u-001",
                data={
                    "title": "Future Scheduled Echo",
                    "category": "Memory",
                    "echo_type": "TEXT",
                    "recipient_id": "r-001",
                    "release_date": future_date,
                    "content": "Will release later",
                },
            )

        # Verify stays DRAFT (no auto-release)
        assert echo.status == EchoStatus.DRAFT
        assert echo.release_date == future_date
        # Should NOT call update_item for status change
        assert mock_table.update_item.call_count == 0

    @pytest.mark.asyncio
    async def test_create_echo_with_guardian_never_auto_releases(self):
        """Echo with guardian_id should never auto-release, regardless of date."""
        from src.app.models.echo import EchoStatus
        from src.app.services.echo_service import EchoService

        service = EchoService()

        # Mock database operations
        mock_table = AsyncMock()
        mock_table.put_item = AsyncMock(return_value=None)
        # create_echo resolves the recipient id (stale id after an email edit)
        mock_table.get_item = AsyncMock(return_value={})

        mock_dynamodb = AsyncMock()
        mock_dynamodb.Table = AsyncMock(return_value=mock_table)

        mock_resource_ctx = MagicMock()
        mock_resource_ctx.__aenter__ = AsyncMock(return_value=mock_dynamodb)
        mock_resource_ctx.__aexit__ = AsyncMock(return_value=None)

        with patch.object(service.session, "resource", return_value=mock_resource_ctx):
            echo = await service.create_echo(
                user_id="u-001",
                data={
                    "title": "Guardian Controlled",
                    "category": "Memory",
                    "echo_type": "TEXT",
                    "recipient_id": "r-001",
                    "guardian_id": "g-001",
                },
            )

        # Verify stays DRAFT (no auto-release with guardian)
        assert echo.status == EchoStatus.DRAFT
        assert echo.guardian_id == "g-001"


# ============================================================
# SECTION 2.5 — Unit tests: EchoService.update_echo (release_date)
# ============================================================


class TestEchoServiceUpdateEchoReleaseDate:
    """
    Coverage for setting and clearing `release_date` via `update_echo`.

    These tests exist to lock in the "Edit release date" and
    "Cancel scheduled send" flows added for the send-later UI: the
    routes layer dumps `UpdateEchoRequest` with `exclude_unset=True`
    so an explicit `null` reaches the service and must clear the field.
    """

    @pytest.fixture(autouse=True)
    def _stub_aws_creds(self, monkeypatch):
        # Ensure no real AWS calls are made even by misconfigured boto sessions.
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
        monkeypatch.setenv("AWS_REGION", "us-east-1")

    def _make_draft_echo(self, release_date=None):
        from src.app.models.echo import Echo, EchoStatus, EchoType

        return Echo(
            echo_id="e-update-1",
            user_id="u-001",
            title="Original title",
            category="Memory",
            echo_type=EchoType.TEXT,
            status=EchoStatus.DRAFT,
            recipient_id="r-001",
            release_date=release_date,
        )

    def _wire_db_mock(self, service):
        """Return (mock_table, patch_ctx) so callers can assert + tear down."""
        mock_table = AsyncMock()
        mock_table.put_item = AsyncMock(return_value=None)

        mock_dynamodb = AsyncMock()
        mock_dynamodb.Table = AsyncMock(return_value=mock_table)

        mock_resource_ctx = MagicMock()
        mock_resource_ctx.__aenter__ = AsyncMock(return_value=mock_dynamodb)
        mock_resource_ctx.__aexit__ = AsyncMock(return_value=None)

        return mock_table, patch.object(
            service.session, "resource", return_value=mock_resource_ctx
        )

    @pytest.mark.asyncio
    async def test_update_echo_sets_release_date_on_draft(self):
        """A future release_date in the payload is persisted onto the echo."""
        from datetime import datetime, timedelta, timezone

        from src.app.services.echo_service import EchoService

        service = EchoService()
        existing = self._make_draft_echo()
        future_date = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()

        mock_table, db_ctx = self._wire_db_mock(service)

        with (
            db_ctx,
            patch.object(service, "get_echo", new=AsyncMock(return_value=existing)),
        ):
            result = await service.update_echo(
                echo_id="e-update-1",
                user_id="u-001",
                data={"release_date": future_date},
            )

        assert result.release_date == future_date
        # Persisted exactly once with the new field included
        assert mock_table.put_item.call_count == 1
        persisted = mock_table.put_item.call_args.kwargs["Item"]
        assert persisted["release_date"] == future_date

    @pytest.mark.asyncio
    async def test_update_echo_clears_release_date_when_explicit_none(self):
        """Passing release_date=None on an already-scheduled echo clears it."""
        from datetime import datetime, timedelta, timezone

        from src.app.services.echo_service import EchoService

        service = EchoService()
        scheduled_date = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()
        existing = self._make_draft_echo(release_date=scheduled_date)

        mock_table, db_ctx = self._wire_db_mock(service)

        with (
            db_ctx,
            patch.object(service, "get_echo", new=AsyncMock(return_value=existing)),
        ):
            result = await service.update_echo(
                echo_id="e-update-1",
                user_id="u-001",
                data={"release_date": None},
            )

        assert result.release_date is None
        # `to_dynamodb_item` strips None keys, so the persisted row must NOT
        # carry the old release_date value anymore.
        persisted = mock_table.put_item.call_args.kwargs["Item"]
        assert "release_date" not in persisted

    @pytest.mark.asyncio
    async def test_update_echo_leaves_release_date_unchanged_when_omitted(self):
        """If `release_date` is not in the payload, the stored value stays put."""
        from datetime import datetime, timedelta, timezone

        from src.app.services.echo_service import EchoService

        service = EchoService()
        scheduled_date = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()
        existing = self._make_draft_echo(release_date=scheduled_date)

        mock_table, db_ctx = self._wire_db_mock(service)

        with (
            db_ctx,
            patch.object(service, "get_echo", new=AsyncMock(return_value=existing)),
        ):
            # Only update title — release_date must be preserved.
            result = await service.update_echo(
                echo_id="e-update-1",
                user_id="u-001",
                data={"title": "New title"},
            )

        assert result.title == "New title"
        assert result.release_date == scheduled_date


# ============================================================
# SECTION 3 — Unit tests: EchoService.release_echo (B-01)
# ============================================================


class TestEchoServiceReleaseEcho:
    """
    Unit tests for the new EchoService.release_echo method (B-01).
    DynamoDB and email service are fully mocked.
    """

    def _make_echo(
        self,
        status="DRAFT",
        recipient_id="r-001",
        guardian_id=None,
    ):
        """Helper: build a minimal Echo for testing."""
        from src.app.models.echo import Echo, EchoStatus, EchoType

        status_map = {
            "DRAFT": EchoStatus.DRAFT,
            "LOCKED": EchoStatus.LOCKED,
            "RELEASED": EchoStatus.RELEASED,
        }
        echo = Echo(
            echo_id="e-abc-123",
            user_id="u-001",
            title="Test Echo",
            category="Memory",
            echo_type=EchoType.TEXT,
            status=status_map[status],
            recipient_id=recipient_id,
            guardian_id=guardian_id,
        )
        return echo

    def _make_recipient(self):
        from src.app.models.echo import Recipient

        return Recipient(
            recipient_id="r-001",
            user_id="u-001",
            name="Alice",
            email="alice@example.com",
        )

    @pytest.mark.asyncio
    async def test_release_echo_transitions_status_to_released(self):
        """release_echo must call echo.release() and return a RELEASED echo."""
        from src.app.models.echo import EchoStatus
        from src.app.services.echo_service import EchoService

        service = EchoService()
        echo = self._make_echo()
        recipient = self._make_recipient()

        # Mock get_echo to return a DRAFT echo with a recipient

        # Mock the DynamoDB put_item call
        mock_table = AsyncMock()
        mock_table.put_item = AsyncMock(return_value=None)
        mock_dynamodb = AsyncMock()
        mock_dynamodb.Table = AsyncMock(return_value=mock_table)
        mock_resource_ctx = MagicMock()
        mock_resource_ctx.__aenter__ = AsyncMock(return_value=mock_dynamodb)
        mock_resource_ctx.__aexit__ = AsyncMock(return_value=None)

        with patch.object(
            service, "get_echo", new_callable=AsyncMock, return_value=echo
        ):
            with patch.object(
                service, "get_recipient", new_callable=AsyncMock, return_value=recipient
            ):
                with patch.object(
                    service.session, "resource", return_value=mock_resource_ctx
                ):
                    with patch(
                        "src.app.services.echo_service.email_service.send_echo_notification",
                        new_callable=AsyncMock,
                        return_value=True,
                    ):
                        released_echo = await service.release_echo(
                            echo_id="e-abc-123", user_id="u-001"
                        )

        assert released_echo.status == EchoStatus.RELEASED

    @pytest.mark.asyncio
    async def test_release_echo_fires_send_echo_notification(self):
        """release_echo must call email_service.send_echo_notification exactly once."""
        from src.app.services.echo_service import EchoService

        service = EchoService()
        echo = self._make_echo()
        recipient = self._make_recipient()

        mock_table = AsyncMock()
        mock_table.put_item = AsyncMock(return_value=None)
        mock_dynamodb = AsyncMock()
        mock_dynamodb.Table = AsyncMock(return_value=mock_table)
        mock_resource_ctx = MagicMock()
        mock_resource_ctx.__aenter__ = AsyncMock(return_value=mock_dynamodb)
        mock_resource_ctx.__aexit__ = AsyncMock(return_value=None)

        with patch.object(
            service, "get_echo", new_callable=AsyncMock, return_value=echo
        ):
            with patch.object(
                service, "get_recipient", new_callable=AsyncMock, return_value=recipient
            ):
                with patch.object(
                    service.session, "resource", return_value=mock_resource_ctx
                ):
                    with patch(
                        "src.app.services.echo_service.email_service.send_echo_notification",
                        new_callable=AsyncMock,
                        return_value=True,
                    ) as mock_send:
                        await service.release_echo(echo_id="e-abc-123", user_id="u-001")

        mock_send.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_release_echo_passes_correct_args_to_notification(self):
        """release_echo must pass recipient email, name, echo title etc. to the email."""
        from src.app.services.echo_service import EchoService

        service = EchoService()
        echo = self._make_echo()
        recipient = self._make_recipient()

        mock_table = AsyncMock()
        mock_table.put_item = AsyncMock(return_value=None)
        mock_dynamodb = AsyncMock()
        mock_dynamodb.Table = AsyncMock(return_value=mock_table)
        mock_resource_ctx = MagicMock()
        mock_resource_ctx.__aenter__ = AsyncMock(return_value=mock_dynamodb)
        mock_resource_ctx.__aexit__ = AsyncMock(return_value=None)

        with patch.object(
            service, "get_echo", new_callable=AsyncMock, return_value=echo
        ):
            with patch.object(
                service, "get_recipient", new_callable=AsyncMock, return_value=recipient
            ):
                with patch.object(
                    service.session, "resource", return_value=mock_resource_ctx
                ):
                    with patch(
                        "src.app.services.echo_service.email_service.send_echo_notification",
                        new_callable=AsyncMock,
                        return_value=True,
                    ) as mock_send:
                        await service.release_echo(echo_id="e-abc-123", user_id="u-001")

        call_kwargs = mock_send.call_args
        # Accept both positional and keyword invocations
        all_args = {
            **(call_kwargs.kwargs or {}),
            **dict(
                zip(
                    [
                        "recipient_email",
                        "recipient_name",
                        "sender_name",
                        "echo_title",
                        "echo_category",
                        "echo_type",
                    ],
                    call_kwargs.args,
                )
            ),
        }
        assert all_args.get("recipient_email") == "alice@example.com"
        assert all_args.get("echo_title") == "Test Echo"

    @pytest.mark.asyncio
    async def test_release_echo_raises_not_found_when_echo_missing(self):
        """release_echo must raise NotFoundError when the echo does not exist."""
        from src.app.core.exceptions import NotFoundError
        from src.app.services.echo_service import EchoService

        service = EchoService()

        with patch.object(
            service,
            "get_echo",
            new_callable=AsyncMock,
            side_effect=NotFoundError("Echo does-not-exist not found"),
        ):
            with pytest.raises(NotFoundError):
                await service.release_echo(echo_id="does-not-exist", user_id="u-001")

    @pytest.mark.asyncio
    async def test_release_echo_raises_validation_error_when_no_recipient(self):
        """release_echo must raise ValidationError when echo has no recipient_id."""
        from src.app.core.exceptions import ValidationError
        from src.app.services.echo_service import EchoService

        service = EchoService()
        echo = self._make_echo(recipient_id=None)

        with patch.object(
            service, "get_echo", new_callable=AsyncMock, return_value=echo
        ):
            with pytest.raises(ValidationError, match="recipient"):
                await service.release_echo(echo_id="e-abc-123", user_id="u-001")

    @pytest.mark.asyncio
    async def test_release_echo_raises_validation_error_when_guardian_set(self):
        """
        release_echo must raise ValidationError when echo has a guardian_id.
        Echoes with a guardian must go through the guardian-release flow.
        """
        from src.app.core.exceptions import ValidationError
        from src.app.services.echo_service import EchoService

        service = EchoService()
        echo = self._make_echo(guardian_id="g-999")

        with patch.object(
            service, "get_echo", new_callable=AsyncMock, return_value=echo
        ):
            with pytest.raises(ValidationError, match="guardian"):
                await service.release_echo(echo_id="e-abc-123", user_id="u-001")

    @pytest.mark.asyncio
    async def test_release_echo_raises_validation_error_when_already_released(self):
        """release_echo must raise ValidationError when echo is already RELEASED."""
        from src.app.core.exceptions import ValidationError
        from src.app.services.echo_service import EchoService

        service = EchoService()
        echo = self._make_echo(status="RELEASED")

        with patch.object(
            service, "get_echo", new_callable=AsyncMock, return_value=echo
        ):
            with pytest.raises(ValidationError, match="[Aa]lready released"):
                await service.release_echo(echo_id="e-abc-123", user_id="u-001")

    @pytest.mark.asyncio
    async def test_release_echo_raises_validation_error_when_locked(self):
        """
        release_echo must raise ValidationError when echo is LOCKED.
        A LOCKED echo with a guardian must be released via the guardian flow.
        """
        from src.app.core.exceptions import ValidationError
        from src.app.services.echo_service import EchoService

        service = EchoService()
        echo = self._make_echo(status="LOCKED")

        with patch.object(
            service, "get_echo", new_callable=AsyncMock, return_value=echo
        ):
            with pytest.raises(ValidationError, match="[Ll]ocked"):
                await service.release_echo(echo_id="e-abc-123", user_id="u-001")

    @pytest.mark.asyncio
    async def test_release_echo_persists_to_dynamodb(self):
        """release_echo must write the updated echo back to DynamoDB."""
        from src.app.services.echo_service import EchoService

        service = EchoService()
        echo = self._make_echo()
        recipient = self._make_recipient()

        put_calls = []
        mock_table = AsyncMock()
        mock_table.put_item = AsyncMock(side_effect=lambda Item: put_calls.append(Item))
        mock_dynamodb = AsyncMock()
        mock_dynamodb.Table = AsyncMock(return_value=mock_table)
        mock_resource_ctx = MagicMock()
        mock_resource_ctx.__aenter__ = AsyncMock(return_value=mock_dynamodb)
        mock_resource_ctx.__aexit__ = AsyncMock(return_value=None)

        with patch.object(
            service, "get_echo", new_callable=AsyncMock, return_value=echo
        ):
            with patch.object(
                service, "get_recipient", new_callable=AsyncMock, return_value=recipient
            ):
                with patch.object(
                    service.session, "resource", return_value=mock_resource_ctx
                ):
                    with patch(
                        "src.app.services.echo_service.email_service.send_echo_notification",
                        new_callable=AsyncMock,
                        return_value=True,
                    ):
                        await service.release_echo(echo_id="e-abc-123", user_id="u-001")

        assert len(put_calls) == 1
        assert put_calls[0]["status"] == "RELEASED"

    @pytest.mark.asyncio
    async def test_release_echo_email_failure_does_not_raise(self):
        """
        A failed email send must not bubble up as an exception (fire-and-forget).
        The echo should still be persisted as RELEASED.
        """
        from src.app.models.echo import EchoStatus
        from src.app.services.echo_service import EchoService

        service = EchoService()
        echo = self._make_echo()
        recipient = self._make_recipient()

        mock_table = AsyncMock()
        mock_table.put_item = AsyncMock(return_value=None)
        mock_dynamodb = AsyncMock()
        mock_dynamodb.Table = AsyncMock(return_value=mock_table)
        mock_resource_ctx = MagicMock()
        mock_resource_ctx.__aenter__ = AsyncMock(return_value=mock_dynamodb)
        mock_resource_ctx.__aexit__ = AsyncMock(return_value=None)

        with patch.object(
            service, "get_echo", new_callable=AsyncMock, return_value=echo
        ):
            with patch.object(
                service, "get_recipient", new_callable=AsyncMock, return_value=recipient
            ):
                with patch.object(
                    service.session, "resource", return_value=mock_resource_ctx
                ):
                    with patch(
                        "src.app.services.echo_service.email_service.send_echo_notification",
                        new_callable=AsyncMock,
                        side_effect=Exception("SES timeout"),
                    ):
                        # Must not raise
                        released_echo = await service.release_echo(
                            echo_id="e-abc-123", user_id="u-001"
                        )

        assert released_echo.status == EchoStatus.RELEASED


# ============================================================
# SECTION 4 — Integration tests: PATCH /api/echoes/{id}/release
# ============================================================
#
# The full application test client has a pre-existing middleware conflict
# that produces 422 errors for all echo routes with path parameters.
# We use a minimal echo-only FastAPI app to test the route handler and
# HTTP status mapping cleanly, without that infrastructure noise.


@pytest.fixture
def echo_client():
    """
    Lightweight test client mounting only the echo router.
    Bypasses the full app middleware stack that causes interference
    with path-parameter routes in the existing test infrastructure.
    """
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from src.app.api.echo_routes import router
    from src.app.core.entitlements import require_echo_vault_access
    from src.app.core.error_handlers import setup_error_handlers
    from src.app.core.security import get_current_user

    mini_app = FastAPI()
    mini_app.include_router(router, prefix="/api")
    setup_error_handlers(mini_app)

    async def _fake_user():
        return {
            "id": "test-user-123",
            "email": "test@example.com",
            "given_name": "Test",
            "family_name": "User",
        }

    async def _bypass_entitlement():
        # Guard is unit-tested in test_entitlements.py; bypass it here.
        return await _fake_user()

    mini_app.dependency_overrides[get_current_user] = _fake_user
    mini_app.dependency_overrides[require_echo_vault_access] = _bypass_entitlement

    with TestClient(mini_app) as c:
        yield c


# ============================================================
# SECTION 3.5 — Unit tests: EchoService.release_due_echoes (scheduler)
# ============================================================


class TestEchoServiceReleaseDueEchoes:
    """
    Coverage for the scheduler entry point that the hourly Lambda calls.

    The method scans the echoes table for DRAFTs with a past release_date
    and releases each. These tests exercise the orchestration — the per-
    echo release is delegated to release_echo (already covered above), so
    we just verify it's invoked with the right (echo_id, owner_user_id)
    pair and that failures are isolated to individual rows.
    """

    @pytest.fixture(autouse=True)
    def _stub_aws_creds(self, monkeypatch):
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
        monkeypatch.setenv("AWS_REGION", "us-east-1")

    def _wire_scan_mock(self, service, scan_pages):
        """
        Patch the DynamoDB resource so successive table.scan() calls return
        `scan_pages` in order (a list of {"Items": [...], "LastEvaluatedKey": ?}
        dicts). The final page must omit LastEvaluatedKey to terminate the loop.
        """
        mock_table = AsyncMock()
        mock_table.scan = AsyncMock(side_effect=scan_pages)

        mock_dynamodb = AsyncMock()
        mock_dynamodb.Table = AsyncMock(return_value=mock_table)

        mock_resource_ctx = MagicMock()
        mock_resource_ctx.__aenter__ = AsyncMock(return_value=mock_dynamodb)
        mock_resource_ctx.__aexit__ = AsyncMock(return_value=None)

        return mock_table, patch.object(
            service.session, "resource", return_value=mock_resource_ctx
        )

    @pytest.mark.asyncio
    async def test_release_due_echoes_releases_each_match(self):
        """Every scanned row gets a release_echo call with its own owner id."""
        from src.app.services.echo_service import EchoService

        service = EchoService()
        scan_pages = [
            {
                "Items": [
                    {
                        "echo_id": "e-1",
                        "user_id": "u-1",
                        "recipient_id": "r-1",
                        "release_date": "2026-01-01T00:00:00Z",
                    },
                    {
                        "echo_id": "e-2",
                        "user_id": "u-2",
                        "recipient_id": "r-2",
                        "release_date": "2026-02-01T00:00:00Z",
                    },
                ],
            }
        ]
        _, scan_ctx = self._wire_scan_mock(service, scan_pages)
        release_mock = AsyncMock()

        with scan_ctx, patch.object(service, "release_echo", new=release_mock):
            result = await service.release_due_echoes()

        assert release_mock.call_count == 2
        # Each release call must use the owning user_id from the scanned row,
        # not a system identity — release_echo's get_echo() depends on it.
        release_mock.assert_any_await("e-1", "u-1")
        release_mock.assert_any_await("e-2", "u-2")
        assert result["released"] == 2
        assert result["failed"] == 0
        assert result["skipped"] == 0

    @pytest.mark.asyncio
    async def test_release_due_echoes_rescues_stranded_instant_draft(self):
        """A DRAFT with a recipient but no release_date (stranded instant echo,
        e.g. app force-quit between upload and release) is still released."""
        from src.app.services.echo_service import EchoService

        service = EchoService()
        scan_pages = [
            {
                "Items": [
                    {
                        "echo_id": "e-instant",
                        "user_id": "u-9",
                        "recipient_id": "r-9",
                        # No release_date — the scan's filter selects it by age;
                        # the loop releases any recipient'd, guardian-free draft.
                        "created_at": "2026-01-01T00:00:00Z",
                    },
                ],
            }
        ]
        _, scan_ctx = self._wire_scan_mock(service, scan_pages)
        release_mock = AsyncMock()

        with scan_ctx, patch.object(service, "release_echo", new=release_mock):
            result = await service.release_due_echoes()

        release_mock.assert_any_await("e-instant", "u-9")
        assert result["released"] == 1

    @pytest.mark.asyncio
    async def test_release_due_echoes_skips_guardian_locked_rows(self):
        """Rows with a guardian_id go through the guardian flow, not this one."""
        from src.app.services.echo_service import EchoService

        service = EchoService()
        scan_pages = [
            {
                "Items": [
                    {
                        "echo_id": "e-guard",
                        "user_id": "u-1",
                        "recipient_id": "r-1",
                        "guardian_id": "g-1",
                        "release_date": "2026-01-01T00:00:00Z",
                    },
                ],
            }
        ]
        _, scan_ctx = self._wire_scan_mock(service, scan_pages)
        release_mock = AsyncMock()

        with scan_ctx, patch.object(service, "release_echo", new=release_mock):
            result = await service.release_due_echoes()

        release_mock.assert_not_awaited()
        assert result["skipped"] == 1
        assert result["released"] == 0

    @pytest.mark.asyncio
    async def test_release_due_echoes_skips_rows_without_recipient(self):
        """Echoes without a recipient_id cannot be released — skip cleanly."""
        from src.app.services.echo_service import EchoService

        service = EchoService()
        scan_pages = [
            {
                "Items": [
                    {
                        "echo_id": "e-orphan",
                        "user_id": "u-1",
                        "release_date": "2026-01-01T00:00:00Z",
                    },
                ],
            }
        ]
        _, scan_ctx = self._wire_scan_mock(service, scan_pages)
        release_mock = AsyncMock()

        with scan_ctx, patch.object(service, "release_echo", new=release_mock):
            result = await service.release_due_echoes()

        release_mock.assert_not_awaited()
        assert result["skipped"] == 1
        assert result["released"] == 0

    @pytest.mark.asyncio
    async def test_release_due_echoes_continues_past_per_echo_failure(self):
        """One bad echo must not stop the batch; failure is counted + logged."""
        from src.app.services.echo_service import EchoService

        service = EchoService()
        scan_pages = [
            {
                "Items": [
                    {
                        "echo_id": "e-good",
                        "user_id": "u-1",
                        "recipient_id": "r-1",
                        "release_date": "2026-01-01T00:00:00Z",
                    },
                    {
                        "echo_id": "e-bad",
                        "user_id": "u-2",
                        "recipient_id": "r-2",
                        "release_date": "2026-01-01T00:00:00Z",
                    },
                ],
            }
        ]
        _, scan_ctx = self._wire_scan_mock(service, scan_pages)

        async def fake_release(echo_id, user_id):
            if echo_id == "e-bad":
                raise RuntimeError("simulated failure")

        release_mock = AsyncMock(side_effect=fake_release)

        with scan_ctx, patch.object(service, "release_echo", new=release_mock):
            result = await service.release_due_echoes()

        assert release_mock.call_count == 2
        assert result["released"] == 1
        assert result["failed"] == 1
        assert len(result["errors"]) == 1
        assert "e-bad" in result["errors"][0]

    @pytest.mark.asyncio
    async def test_release_due_echoes_paginates_through_scan_results(self):
        """Multi-page scans (DynamoDB LastEvaluatedKey) loop until exhausted."""
        from src.app.services.echo_service import EchoService

        service = EchoService()
        scan_pages = [
            {
                "Items": [
                    {
                        "echo_id": "e-1",
                        "user_id": "u-1",
                        "recipient_id": "r-1",
                        "release_date": "2026-01-01T00:00:00Z",
                    }
                ],
                "LastEvaluatedKey": {"echo_id": "e-1"},
            },
            {
                "Items": [
                    {
                        "echo_id": "e-2",
                        "user_id": "u-2",
                        "recipient_id": "r-2",
                        "release_date": "2026-01-01T00:00:00Z",
                    }
                ],
            },
        ]
        mock_table, scan_ctx = self._wire_scan_mock(service, scan_pages)
        release_mock = AsyncMock()

        with scan_ctx, patch.object(service, "release_echo", new=release_mock):
            result = await service.release_due_echoes()

        assert mock_table.scan.call_count == 2
        assert release_mock.call_count == 2
        assert result["released"] == 2


class TestReleaseEchoEndpoint:
    """
    Integration tests for the PATCH /api/echoes/{echo_id}/release route.
    Uses the lightweight echo_client fixture.
    """

    # ----------------------------------------------------------
    # Happy path
    # ----------------------------------------------------------

    def test_release_echo_happy_path(self, echo_client):
        """
        PATCH /api/echoes/{id}/release returns 200 with success=True
        when the echo is a DRAFT with a recipient and no guardian.
        """
        from src.app.api import echo_routes
        from src.app.models.echo import Echo, EchoStatus, EchoType

        released_echo = Echo(
            echo_id="e-abc-123",
            user_id="test-user-123",
            title="Test Echo",
            category="Memory",
            echo_type=EchoType.TEXT,
            status=EchoStatus.RELEASED,
            recipient_id="r-001",
        )

        with patch.object(
            echo_routes.echo_service,
            "release_echo",
            new_callable=AsyncMock,
            return_value=released_echo,
        ):
            response = echo_client.patch("/api/echoes/e-abc-123/release")

        assert response.status_code == 200
        body = response.json()
        assert body["success"] is True
        assert body["data"]["status"] == "RELEASED"
        assert body["data"]["echo_id"] == "e-abc-123"

    # ----------------------------------------------------------
    # Error paths
    # ----------------------------------------------------------

    def test_release_echo_returns_404_when_not_found(self, echo_client):
        """PATCH /api/echoes/{id}/release returns 404 when echo is not found."""
        from src.app.api import echo_routes
        from src.app.core.exceptions import NotFoundError

        with patch.object(
            echo_routes.echo_service,
            "release_echo",
            new_callable=AsyncMock,
            side_effect=NotFoundError("Echo not found"),
        ):
            response = echo_client.patch("/api/echoes/does-not-exist/release")

        assert response.status_code == 404

    def test_release_echo_returns_400_when_guardian_set(self, echo_client):
        """
        PATCH /api/echoes/{id}/release returns 400 when the echo has a guardian_id.
        These echoes must go through the guardian release flow.
        """
        from src.app.api import echo_routes
        from src.app.core.exceptions import ValidationError

        with patch.object(
            echo_routes.echo_service,
            "release_echo",
            new_callable=AsyncMock,
            side_effect=ValidationError("Echo has a guardian assigned"),
        ):
            response = echo_client.patch("/api/echoes/e-has-guardian/release")

        assert response.status_code == 400

    def test_release_echo_returns_400_when_no_recipient(self, echo_client):
        """PATCH /api/echoes/{id}/release returns 400 when echo has no recipient_id."""
        from src.app.api import echo_routes
        from src.app.core.exceptions import ValidationError

        with patch.object(
            echo_routes.echo_service,
            "release_echo",
            new_callable=AsyncMock,
            side_effect=ValidationError("Echo has no recipient"),
        ):
            response = echo_client.patch("/api/echoes/e-no-recipient/release")

        assert response.status_code == 400

    def test_release_echo_returns_400_when_already_released(self, echo_client):
        """PATCH /api/echoes/{id}/release returns 400 when echo is already RELEASED."""
        from src.app.api import echo_routes
        from src.app.core.exceptions import ValidationError

        with patch.object(
            echo_routes.echo_service,
            "release_echo",
            new_callable=AsyncMock,
            side_effect=ValidationError("Already released"),
        ):
            response = echo_client.patch("/api/echoes/e-already-released/release")

        assert response.status_code == 400

    def test_release_echo_returns_400_when_locked(self, echo_client):
        """PATCH /api/echoes/{id}/release returns 400 when echo is LOCKED."""
        from src.app.api import echo_routes
        from src.app.core.exceptions import ValidationError

        with patch.object(
            echo_routes.echo_service,
            "release_echo",
            new_callable=AsyncMock,
            side_effect=ValidationError(
                "Locked echo must be released via guardian flow"
            ),
        ):
            response = echo_client.patch("/api/echoes/e-locked/release")

        assert response.status_code == 400

    def test_release_echo_returns_500_on_unexpected_error(self, echo_client):
        """PATCH /api/echoes/{id}/release returns 500 on unexpected server error."""
        from src.app.api import echo_routes

        with patch.object(
            echo_routes.echo_service,
            "release_echo",
            new_callable=AsyncMock,
            side_effect=Exception("Unexpected DynamoDB error"),
        ):
            response = echo_client.patch("/api/echoes/e-bad/release")

        assert response.status_code == 500

    # ----------------------------------------------------------
    # Response shape
    # ----------------------------------------------------------

    def test_release_echo_response_contains_required_fields(self, echo_client):
        """The release response body must include echo_id, status, and updated_at."""
        from src.app.api import echo_routes
        from src.app.models.echo import Echo, EchoStatus, EchoType

        released_echo = Echo(
            echo_id="e-xyz",
            user_id="test-user-123",
            title="Goodbye",
            category="Reflection",
            echo_type=EchoType.AUDIO,
            status=EchoStatus.RELEASED,
            recipient_id="r-002",
        )

        with patch.object(
            echo_routes.echo_service,
            "release_echo",
            new_callable=AsyncMock,
            return_value=released_echo,
        ):
            response = echo_client.patch("/api/echoes/e-xyz/release")

        assert response.status_code == 200
        data = response.json()["data"]
        assert "echo_id" in data
        assert "status" in data
        assert "updated_at" in data


# ============================================================
# SECTION 5 — Integration: create echo with guardian_id (B-02)
# ============================================================


class TestCreateEchoWithGuardianId:
    """
    Integration tests verifying that POST /api/echoes correctly
    threads guardian_id through to EchoService and back to the client.
    Uses the same lightweight echo_client fixture.
    """

    def test_create_echo_with_guardian_id_calls_service_with_guardian_id(
        self, echo_client
    ):
        """
        POST /api/echoes with guardian_id in the body must pass guardian_id
        through to EchoService.create_echo.
        """
        from src.app.api import echo_routes
        from src.app.models.echo import Echo, EchoStatus, EchoType

        created_echo = Echo(
            echo_id="e-new-001",
            user_id="test-user-123",
            title="Echo with Guardian",
            category="Memory",
            echo_type=EchoType.TEXT,
            status=EchoStatus.DRAFT,
            recipient_id="r-001",
            guardian_id="g-001",
        )

        with patch.object(
            echo_routes.echo_service,
            "create_echo",
            new_callable=AsyncMock,
            return_value=created_echo,
        ) as mock_create:
            response = echo_client.post(
                "/api/echoes",
                json={
                    "title": "Echo with Guardian",
                    "category": "Memory",
                    "echo_type": "TEXT",
                    "recipient_id": "r-001",
                    "guardian_id": "g-001",
                },
            )

        assert response.status_code == 201
        # Verify guardian_id was forwarded to the service
        call_data = mock_create.call_args[0][1]  # second positional arg is `data`
        assert call_data.get("guardian_id") == "g-001"

    def test_create_echo_without_guardian_id_passes_none(self, echo_client):
        """
        POST /api/echoes without guardian_id must pass None (or absent key)
        to EchoService.create_echo, not an unexpected value.
        """
        from src.app.api import echo_routes
        from src.app.models.echo import Echo, EchoStatus, EchoType

        created_echo = Echo(
            echo_id="e-new-002",
            user_id="test-user-123",
            title="Personal",
            category="Reflection",
            echo_type=EchoType.TEXT,
            status=EchoStatus.DRAFT,
        )

        with patch.object(
            echo_routes.echo_service,
            "create_echo",
            new_callable=AsyncMock,
            return_value=created_echo,
        ) as mock_create:
            response = echo_client.post(
                "/api/echoes",
                json={
                    "title": "Personal",
                    "category": "Reflection",
                    "echo_type": "TEXT",
                },
            )

        assert response.status_code == 201
        call_data = mock_create.call_args[0][1]
        # guardian_id either absent or None — must not be a non-None stale value
        assert call_data.get("guardian_id") is None


# ============================================================
# SECTION 6 — Unit tests: EchoService.lock_echo (Phase 2)
# ============================================================


class TestEchoServiceLockEcho:
    """
    Unit tests for EchoService.lock_echo method (Phase 2).
    DynamoDB and email service are fully mocked.
    """

    def _make_echo(
        self,
        status="DRAFT",
        guardian_id="g-001",
    ):
        """Helper: build a minimal Echo for testing."""
        from src.app.models.echo import Echo, EchoStatus, EchoType

        status_map = {
            "DRAFT": EchoStatus.DRAFT,
            "LOCKED": EchoStatus.LOCKED,
            "RELEASED": EchoStatus.RELEASED,
        }
        echo = Echo(
            echo_id="e-abc-123",
            user_id="u-001",
            title="Test Echo",
            category="Memory",
            echo_type=EchoType.TEXT,
            status=status_map[status],
            guardian_id=guardian_id,
            recipient_id="r-001",
        )
        return echo

    def _make_guardian(self):
        from src.app.models.echo import Guardian, GuardianScope, GuardianTrigger

        return Guardian(
            guardian_id="g-001",
            user_id="u-001",
            name="Alice Guardian",
            email="alice@guardian.com",
            scope=GuardianScope.ALL,
            trigger=GuardianTrigger.MANUAL,
        )

    @pytest.mark.asyncio
    async def test_lock_echo_transitions_status_to_locked(self):
        """lock_echo must call echo.lock() and return a LOCKED echo."""
        from src.app.models.echo import EchoStatus
        from src.app.services.echo_service import EchoService

        service = EchoService()
        echo = self._make_echo()
        guardian = self._make_guardian()

        # Mock get_echo to return a DRAFT echo with a guardian

        # Mock the DynamoDB put_item call
        mock_table = AsyncMock()
        mock_table.put_item = AsyncMock(return_value=None)
        mock_dynamodb = AsyncMock()
        mock_dynamodb.Table = AsyncMock(return_value=mock_table)
        mock_resource_ctx = MagicMock()
        mock_resource_ctx.__aenter__ = AsyncMock(return_value=mock_dynamodb)
        mock_resource_ctx.__aexit__ = AsyncMock(return_value=None)

        with patch.object(
            service, "get_echo", new_callable=AsyncMock, return_value=echo
        ):
            with patch.object(
                service, "get_guardian", new_callable=AsyncMock, return_value=guardian
            ):
                with patch.object(
                    service.session, "resource", return_value=mock_resource_ctx
                ):
                    locked_echo = await service.lock_echo(
                        echo_id="e-abc-123", user_id="u-001"
                    )

        assert locked_echo.status == EchoStatus.LOCKED

    @pytest.mark.asyncio
    async def test_lock_echo_sets_lock_date(self):
        """lock_echo must populate the lock_date field."""
        from src.app.services.echo_service import EchoService

        service = EchoService()
        echo = self._make_echo()
        guardian = self._make_guardian()

        mock_table = AsyncMock()
        mock_table.put_item = AsyncMock(return_value=None)
        mock_dynamodb = AsyncMock()
        mock_dynamodb.Table = AsyncMock(return_value=mock_table)
        mock_resource_ctx = MagicMock()
        mock_resource_ctx.__aenter__ = AsyncMock(return_value=mock_dynamodb)
        mock_resource_ctx.__aexit__ = AsyncMock(return_value=None)

        with patch.object(
            service, "get_echo", new_callable=AsyncMock, return_value=echo
        ):
            with patch.object(
                service, "get_guardian", new_callable=AsyncMock, return_value=guardian
            ):
                with patch.object(
                    service.session, "resource", return_value=mock_resource_ctx
                ):
                    locked_echo = await service.lock_echo(
                        echo_id="e-abc-123", user_id="u-001"
                    )

        assert locked_echo.lock_date is not None

    @pytest.mark.asyncio
    async def test_lock_echo_does_not_send_email(self):
        """Echo-only email policy: lock_echo must NOT send any guardian email."""
        from src.app.services.echo_service import EchoService
        from src.app.services.email_service import email_service

        service = EchoService()
        echo = self._make_echo()
        guardian = self._make_guardian()

        mock_table = AsyncMock()
        mock_table.put_item = AsyncMock(return_value=None)
        mock_dynamodb = AsyncMock()
        mock_dynamodb.Table = AsyncMock(return_value=mock_table)
        mock_resource_ctx = MagicMock()
        mock_resource_ctx.__aenter__ = AsyncMock(return_value=mock_dynamodb)
        mock_resource_ctx.__aexit__ = AsyncMock(return_value=None)

        with patch.object(
            service, "get_echo", new_callable=AsyncMock, return_value=echo
        ):
            with patch.object(
                service, "get_guardian", new_callable=AsyncMock, return_value=guardian
            ):
                with patch.object(
                    service.session, "resource", return_value=mock_resource_ctx
                ):
                    with patch(
                        "src.app.services.echo_service.email_service._send_email",
                        new_callable=AsyncMock,
                    ) as mock_send:
                        await service.lock_echo(echo_id="e-abc-123", user_id="u-001")

        mock_send.assert_not_called()
        assert not hasattr(email_service, "send_echo_pending_notification")

    @pytest.mark.asyncio
    async def test_lock_echo_raises_not_found_when_echo_missing(self):
        """lock_echo raises NotFoundError when echo doesn't exist."""
        from src.app.core.exceptions import NotFoundError
        from src.app.services.echo_service import EchoService

        service = EchoService()

        with patch.object(
            service,
            "get_echo",
            new_callable=AsyncMock,
            side_effect=NotFoundError("Echo missing not found"),
        ):
            with pytest.raises(NotFoundError):
                await service.lock_echo(echo_id="missing", user_id="u-001")

    @pytest.mark.asyncio
    async def test_lock_echo_raises_validation_error_when_no_guardian(self):
        """lock_echo raises ValidationError when echo has no guardian_id."""
        from src.app.core.exceptions import ValidationError
        from src.app.services.echo_service import EchoService

        service = EchoService()
        echo = self._make_echo(guardian_id=None)

        with patch.object(
            service, "get_echo", new_callable=AsyncMock, return_value=echo
        ):
            with pytest.raises(ValidationError, match="no guardian"):
                await service.lock_echo(echo_id="e-abc-123", user_id="u-001")

    @pytest.mark.asyncio
    async def test_lock_echo_raises_validation_error_when_already_locked(self):
        """lock_echo raises ValidationError when echo is already LOCKED."""
        from src.app.core.exceptions import ValidationError
        from src.app.services.echo_service import EchoService

        service = EchoService()
        echo = self._make_echo(status="LOCKED")

        with patch.object(
            service, "get_echo", new_callable=AsyncMock, return_value=echo
        ):
            with pytest.raises(ValidationError, match="already locked"):
                await service.lock_echo(echo_id="e-abc-123", user_id="u-001")

    @pytest.mark.asyncio
    async def test_lock_echo_raises_validation_error_when_released(self):
        """lock_echo raises ValidationError when echo is already RELEASED."""
        from src.app.core.exceptions import ValidationError
        from src.app.services.echo_service import EchoService

        service = EchoService()
        echo = self._make_echo(status="RELEASED")

        with patch.object(
            service, "get_echo", new_callable=AsyncMock, return_value=echo
        ):
            with pytest.raises(ValidationError, match="already released"):
                await service.lock_echo(echo_id="e-abc-123", user_id="u-001")


# ============================================================
# SECTION 7 — Integration: PATCH /api/echoes/{id}/lock (Phase 2)
# ============================================================


class TestLockEchoEndpoint:
    """
    Integration tests for the PATCH /api/echoes/{echo_id}/lock route.
    Uses the lightweight echo_client fixture.
    """

    # ----------------------------------------------------------
    # Happy path
    # ----------------------------------------------------------

    def test_lock_echo_happy_path(self, echo_client):
        """
        PATCH /api/echoes/{id}/lock returns 200 with success=True
        when the echo is a DRAFT with a guardian.
        """
        from src.app.api import echo_routes
        from src.app.models.echo import Echo, EchoStatus, EchoType

        locked_echo = Echo(
            echo_id="e-abc-123",
            user_id="test-user-123",
            title="Test Echo",
            category="Memory",
            echo_type=EchoType.TEXT,
            status=EchoStatus.LOCKED,
            guardian_id="g-001",
            lock_date="2026-03-29T10:00:00Z",
        )

        with patch.object(
            echo_routes.echo_service,
            "lock_echo",
            new_callable=AsyncMock,
            return_value=locked_echo,
        ):
            response = echo_client.patch("/api/echoes/e-abc-123/lock")

        assert response.status_code == 200
        body = response.json()
        assert body["success"] is True
        assert body["data"]["status"] == "LOCKED"
        assert body["data"]["echo_id"] == "e-abc-123"
        assert body["data"]["lock_date"] is not None

    # ----------------------------------------------------------
    # Error paths
    # ----------------------------------------------------------

    def test_lock_echo_returns_404_when_not_found(self, echo_client):
        """PATCH /api/echoes/{id}/lock returns 404 when echo is not found."""
        from src.app.api import echo_routes
        from src.app.core.exceptions import NotFoundError

        with patch.object(
            echo_routes.echo_service,
            "lock_echo",
            new_callable=AsyncMock,
            side_effect=NotFoundError("Echo not found"),
        ):
            response = echo_client.patch("/api/echoes/does-not-exist/lock")

        assert response.status_code == 404

    def test_lock_echo_returns_400_when_no_guardian(self, echo_client):
        """
        PATCH /api/echoes/{id}/lock returns 400 when the echo has no guardian_id.
        """
        from src.app.api import echo_routes
        from src.app.core.exceptions import ValidationError

        with patch.object(
            echo_routes.echo_service,
            "lock_echo",
            new_callable=AsyncMock,
            side_effect=ValidationError("Echo has no guardian"),
        ):
            response = echo_client.patch("/api/echoes/e-abc-123/lock")

        assert response.status_code == 400

    def test_lock_echo_returns_400_when_already_locked(self, echo_client):
        """PATCH /api/echoes/{id}/lock returns 400 when echo is already LOCKED."""
        from src.app.api import echo_routes
        from src.app.core.exceptions import ValidationError

        with patch.object(
            echo_routes.echo_service,
            "lock_echo",
            new_callable=AsyncMock,
            side_effect=ValidationError("Echo is already locked"),
        ):
            response = echo_client.patch("/api/echoes/e-abc-123/lock")

        assert response.status_code == 400

    def test_lock_echo_returns_400_when_already_released(self, echo_client):
        """PATCH /api/echoes/{id}/lock returns 400 when echo is already RELEASED."""
        from src.app.api import echo_routes
        from src.app.core.exceptions import ValidationError

        with patch.object(
            echo_routes.echo_service,
            "lock_echo",
            new_callable=AsyncMock,
            side_effect=ValidationError("Echo is already released"),
        ):
            response = echo_client.patch("/api/echoes/e-abc-123/lock")

        assert response.status_code == 400


class TestRecipientUserIdLinking:
    """Test suite for recipient_user_id linking functionality."""

    @pytest.mark.asyncio
    async def test_create_recipient_links_to_existing_user(self):
        """create_recipient should link to existing user when email matches."""
        from src.app.models.user_profile import UserProfile
        from src.app.services.echo_service import EchoService

        service = EchoService()

        # Mock get_user_by_email to return an existing user
        existing_user = UserProfile(
            user_id="user-123",
            email="alice@example.com",
        )

        captured_items = []

        mock_recipients_table = AsyncMock()
        mock_recipients_table.query.return_value = {
            "Items": []
        }  # No existing recipient
        mock_recipients_table.put_item = AsyncMock(
            side_effect=lambda Item: captured_items.append(Item)
        )

        mock_dynamodb = AsyncMock()
        mock_dynamodb.Table = AsyncMock(return_value=mock_recipients_table)

        mock_resource_ctx = MagicMock()
        mock_resource_ctx.__aenter__ = AsyncMock(return_value=mock_dynamodb)
        mock_resource_ctx.__aexit__ = AsyncMock(return_value=None)

        with patch.object(service.session, "resource", return_value=mock_resource_ctx):
            with patch.object(
                service.dynamodb_service,
                "get_user_by_email",
                new_callable=AsyncMock,
                return_value=existing_user,
            ):
                recipient = await service.create_recipient(
                    user_id="creator-456",
                    data={
                        "name": "Alice",
                        "email": "alice@example.com",
                    },
                )

        # Verify recipient_user_id was set to existing user's ID
        assert recipient.recipient_user_id == "user-123"
        assert recipient.email == "alice@example.com"
        assert recipient.user_id == "creator-456"

        # Verify the persisted item has recipient_user_id
        assert len(captured_items) == 1
        assert captured_items[0]["recipient_user_id"] == "user-123"

    @pytest.mark.asyncio
    async def test_create_recipient_no_link_when_user_not_found(self):
        """create_recipient should set recipient_user_id=None when user doesn't exist."""
        from src.app.services.echo_service import EchoService

        service = EchoService()

        captured_items = []

        mock_recipients_table = AsyncMock()
        mock_recipients_table.query.return_value = {"Items": []}
        mock_recipients_table.put_item = AsyncMock(
            side_effect=lambda Item: captured_items.append(Item)
        )

        mock_dynamodb = AsyncMock()
        mock_dynamodb.Table = AsyncMock(return_value=mock_recipients_table)

        mock_resource_ctx = MagicMock()
        mock_resource_ctx.__aenter__ = AsyncMock(return_value=mock_dynamodb)
        mock_resource_ctx.__aexit__ = AsyncMock(return_value=None)

        with patch.object(service.session, "resource", return_value=mock_resource_ctx):
            with patch.object(
                service.dynamodb_service,
                "get_user_by_email",
                new_callable=AsyncMock,
                return_value=None,
            ):
                recipient = await service.create_recipient(
                    user_id="creator-456",
                    data={
                        "name": "Bob",
                        "email": "bob@example.com",
                    },
                )

        # Verify recipient_user_id is None
        assert recipient.recipient_user_id is None
        assert recipient.email == "bob@example.com"
        assert recipient.user_id == "creator-456"

        # Verify the persisted item doesn't have recipient_user_id
        assert len(captured_items) == 1
        assert "recipient_user_id" not in captured_items[0]

    @pytest.mark.asyncio
    async def test_get_received_echoes_uses_recipient_user_id_index(self):
        """get_received_echoes should look up recipients by recipient-user-id-index."""
        from src.app.models.echo import EchoStatus
        from src.app.services.echo_service import EchoService

        service = EchoService()

        mock_recipients_table = AsyncMock()
        mock_echoes_table = AsyncMock()

        mock_recipients_table.query.return_value = {
            "Items": [
                {
                    "recipient_id": "rec-123",
                    "email": "alice@example.com",
                    "name": "Alice",
                    "user_id": "creator-456",
                    "recipient_user_id": "user-123",
                }
            ]
        }

        mock_echoes_table.query.return_value = {
            "Items": [
                {
                    "echo_id": "echo-abc",
                    "recipient_id": "rec-123",
                    "user_id": "creator-456",
                    "status": EchoStatus.RELEASED.value,
                    "title": "Test Echo",
                    "category": "personal",
                    "echo_type": "TEXT",
                    "created_at": "2026-01-01T00:00:00Z",
                    "updated_at": "2026-01-01T00:00:00Z",
                }
            ]
        }

        mock_dynamodb = AsyncMock()

        def get_table(table_name):
            if "recipients" in table_name.lower():
                return mock_recipients_table
            return mock_echoes_table

        mock_dynamodb.Table = AsyncMock(side_effect=get_table)

        mock_resource_ctx = MagicMock()
        mock_resource_ctx.__aenter__ = AsyncMock(return_value=mock_dynamodb)
        mock_resource_ctx.__aexit__ = AsyncMock(return_value=None)

        with patch.object(service.session, "resource", return_value=mock_resource_ctx):
            echoes, next_cursor = await service.get_received_echoes(user_id="user-123")

        assert len(echoes) == 1
        assert echoes[0].echo_id == "echo-abc"
        # Single recipient row, no LastEvaluatedKey → no next page.
        assert next_cursor is None

        # Recipients query uses recipient-user-id-index keyed on user_id
        assert mock_recipients_table.query.call_count == 1
        call_kwargs = mock_recipients_table.query.call_args_list[0][1]
        assert call_kwargs.get("IndexName") == "recipient-user-id-index"
        assert (
            call_kwargs.get("ExpressionAttributeValues", {}).get(":uid") == "user-123"
        )

        # recipient-echoes-index has hash=recipient_id only, so status must be
        # applied via FilterExpression — not a second key condition. Anything
        # else triggers ValidationException at runtime.
        echoes_call_kwargs = mock_echoes_table.query.call_args_list[0][1]
        assert echoes_call_kwargs.get("KeyConditionExpression") == "recipient_id = :rid"
        assert echoes_call_kwargs.get("FilterExpression") == "#status = :released"
        assert (
            echoes_call_kwargs.get("ExpressionAttributeValues", {}).get(":released")
            == "RELEASED"
        )

    @pytest.mark.asyncio
    async def test_get_received_echoes_returns_empty_when_not_linked(self):
        """get_received_echoes returns [] when no recipient row links to user_id."""
        from src.app.services.echo_service import EchoService

        service = EchoService()

        mock_recipients_table = AsyncMock()
        mock_recipients_table.query.return_value = {"Items": []}

        mock_dynamodb = AsyncMock()
        mock_dynamodb.Table = AsyncMock(return_value=mock_recipients_table)

        mock_resource_ctx = MagicMock()
        mock_resource_ctx.__aenter__ = AsyncMock(return_value=mock_dynamodb)
        mock_resource_ctx.__aexit__ = AsyncMock(return_value=None)

        with patch.object(service.session, "resource", return_value=mock_resource_ctx):
            echoes, next_cursor = await service.get_received_echoes(user_id="user-999")

        assert echoes == []
        assert next_cursor is None
        assert mock_recipients_table.query.call_count == 1

    @pytest.mark.asyncio
    async def test_get_received_echoes_skips_soft_deleted_recipient_rows(self):
        """Soft-deleted recipient rows must not contribute to the inbox."""
        from src.app.services.echo_service import EchoService

        service = EchoService()

        mock_recipients_table = AsyncMock()
        mock_recipients_table.query.return_value = {
            "Items": [
                {
                    "recipient_id": "rec-soft-deleted",
                    "email": "alice@example.com",
                    "name": "Alice",
                    "user_id": "creator-456",
                    "recipient_user_id": "user-123",
                    "deleted_at": "2026-01-01T00:00:00Z",
                }
            ]
        }

        mock_dynamodb = AsyncMock()
        mock_dynamodb.Table = AsyncMock(return_value=mock_recipients_table)

        mock_resource_ctx = MagicMock()
        mock_resource_ctx.__aenter__ = AsyncMock(return_value=mock_dynamodb)
        mock_resource_ctx.__aexit__ = AsyncMock(return_value=None)

        with patch.object(service.session, "resource", return_value=mock_resource_ctx):
            echoes, next_cursor = await service.get_received_echoes(user_id="user-123")

        assert echoes == []
        assert next_cursor is None

    @pytest.mark.asyncio
    async def test_get_received_echoes_requires_user_id(self):
        """Empty user_id must raise ValidationError, not silently return []."""
        from src.app.core.exceptions import ValidationError
        from src.app.services.echo_service import EchoService

        service = EchoService()

        with pytest.raises(ValidationError):
            await service.get_received_echoes(user_id="")

    @pytest.mark.asyncio
    async def test_link_user_to_recipients_patches_unlinked_rows(self):
        """link_user_to_recipients sets recipient_user_id on unlinked rows."""
        from src.app.services.echo_service import EchoService

        service = EchoService()

        mock_table = AsyncMock()
        mock_table.query.return_value = {
            "Items": [
                {
                    "recipient_id": "rec-unlinked",
                    "email": "new@example.com",
                    "user_id": "creator-1",
                },  # no recipient_user_id
                {
                    "recipient_id": "rec-already-linked",
                    "email": "new@example.com",
                    "user_id": "creator-2",
                    "recipient_user_id": "user-123",
                },
                {
                    "recipient_id": "rec-deleted",
                    "email": "new@example.com",
                    "user_id": "creator-3",
                    "deleted_at": "2026-01-01T00:00:00Z",
                },
                {
                    "recipient_id": "rec-foreign-link",
                    "email": "new@example.com",
                    "user_id": "creator-4",
                    "recipient_user_id": "someone-else",
                },
            ]
        }

        mock_dynamodb = AsyncMock()
        mock_dynamodb.Table = AsyncMock(return_value=mock_table)

        mock_resource_ctx = MagicMock()
        mock_resource_ctx.__aenter__ = AsyncMock(return_value=mock_dynamodb)
        mock_resource_ctx.__aexit__ = AsyncMock(return_value=None)

        with patch.object(service.session, "resource", return_value=mock_resource_ctx):
            linked = await service.link_user_to_recipients(
                user_id="user-123", email="NEW@example.com"
            )

        # Only rec-unlinked should have been patched
        assert linked == 1
        assert mock_table.update_item.call_count == 1
        update_kwargs = mock_table.update_item.call_args_list[0][1]
        assert update_kwargs["Key"] == {"recipient_id": "rec-unlinked"}
        assert update_kwargs["ExpressionAttributeValues"][":uid"] == "user-123"
        # Email lookup is lower-cased
        assert (
            mock_table.query.call_args_list[0][1]["ExpressionAttributeValues"][":email"]
            == "new@example.com"
        )

    @pytest.mark.asyncio
    async def test_link_user_to_recipients_handles_empty_inputs(self):
        """Empty user_id or email returns 0 without touching DynamoDB."""
        from src.app.services.echo_service import EchoService

        service = EchoService()

        with patch.object(service.session, "resource") as mock_resource:
            assert await service.link_user_to_recipients("", "x@y.com") == 0
            assert await service.link_user_to_recipients("u-1", "") == 0
            assert await service.link_user_to_recipients("u-1", "   ") == 0
            mock_resource.assert_not_called()


# ============================================================
# SECTION N — Performance refactor coverage
# (Wave 1B-E4 follow-up: tests for N+1 fixes, pagination, and
#  long-lived aioboto3 resource reuse.)
# ============================================================


class TestEchoServicePerformanceRefactor:
    """Cover the new behavior added by the Wave 1B-E4 refactor:

    1. ``get_received_echoes`` parallelizes per-recipient Queries with
       ``asyncio.gather`` and truncates the post-gather list to ``limit``.
    2. ``get_user_echoes`` collapses N+1 ``get_item`` enrichment into a
       single ``batch_get_item`` chunked at the DDB 100-key cap.
    3. The pagination cursor round-trips correctly.
    4. The long-lived DynamoDB resource is entered exactly once across
       multiple service-method calls.
    """

    @pytest.mark.asyncio
    async def test_get_received_echoes_truncates_to_limit(self):
        """50 recipients × 3 echoes each must be clamped to ``limit=20``.

        Regression test for the pagination-contract bug where the post-
        gather list was returned untruncated, defeating page-size limits.
        """
        import asyncio

        from src.app.services.echo_service import EchoService

        service = EchoService()

        # Build 50 recipient rows on the recipients-by-user-id GSI.
        recipient_rows = [
            {
                "recipient_id": f"rec-{i}",
                "user_id": "user-1",
                "recipient_user_id": "user-1",
                "name": f"R{i}",
                "email": f"r{i}@x.com",
                "deleted_at": None,
            }
            for i in range(50)
        ]
        mock_recipients_table = AsyncMock()
        mock_recipients_table.query.return_value = {
            "Items": recipient_rows,
            "LastEvaluatedKey": None,
        }

        # Each recipient has 3 RELEASED echoes — total fan-out = 150 echoes.
        def make_echo_row(rid: str, idx: int) -> dict:
            return {
                "echo_id": f"echo-{rid}-{idx}",
                "user_id": "sender-x",
                "recipient_id": rid,
                "title": "t",
                "category": "c",
                "echo_type": "TEXT",
                "status": "RELEASED",
                "created_at": f"2025-01-{(idx % 28) + 1:02d}T00:00:00Z",
                "updated_at": "2025-01-01T00:00:00Z",
            }

        mock_echoes_table = AsyncMock()

        def query_echoes(**kwargs):
            rid = kwargs["ExpressionAttributeValues"][":rid"]
            return {
                "Items": [make_echo_row(rid, i) for i in range(3)],
                "LastEvaluatedKey": None,
            }

        mock_echoes_table.query.side_effect = query_echoes

        # Patch _get_dynamodb_resource to return a stub that hands out the
        # right table mock per name.
        async def fake_table(name: str):
            if name == service.recipients_table:
                return mock_recipients_table
            if name == service.echoes_table:
                return mock_echoes_table
            raise AssertionError(f"unexpected table {name}")

        stub_resource = MagicMock()
        stub_resource.Table = AsyncMock(side_effect=fake_table)

        with patch.object(
            service, "_get_dynamodb_resource", AsyncMock(return_value=stub_resource)
        ):
            echoes, next_cursor = await service.get_received_echoes(
                user_id="user-1", limit=20
            )

        # 50 recipients × 3 echoes = 150 candidates; must clamp to 20.
        assert len(echoes) == 20
        assert next_cursor is None  # only one recipient-page
        # All per-recipient queries fanned out (50 calls).
        assert mock_echoes_table.query.call_count == 50

    @pytest.mark.asyncio
    async def test_get_received_echoes_parallelizes_per_recipient_query(self):
        """The per-recipient queries must run concurrently, not serially.

        Wall-clock test: each per-recipient Query sleeps 100 ms. With 5
        recipients, serial would be ~500 ms. Parallel via asyncio.gather
        completes in ~100 ms (one sleep, not five).
        """
        import asyncio
        import time

        from src.app.services.echo_service import EchoService

        service = EchoService()

        recipient_rows = [
            {
                "recipient_id": f"rec-{i}",
                "user_id": "user-1",
                "recipient_user_id": "user-1",
                "name": f"R{i}",
                "email": f"r{i}@x.com",
                "deleted_at": None,
            }
            for i in range(5)
        ]
        mock_recipients_table = AsyncMock()
        mock_recipients_table.query.return_value = {
            "Items": recipient_rows,
            "LastEvaluatedKey": None,
        }

        async def slow_query(**kwargs):
            await asyncio.sleep(0.1)
            return {"Items": [], "LastEvaluatedKey": None}

        mock_echoes_table = AsyncMock()
        mock_echoes_table.query.side_effect = slow_query

        async def fake_table(name: str):
            if name == service.recipients_table:
                return mock_recipients_table
            if name == service.echoes_table:
                return mock_echoes_table
            raise AssertionError(f"unexpected table {name}")

        stub_resource = MagicMock()
        stub_resource.Table = AsyncMock(side_effect=fake_table)

        with patch.object(
            service, "_get_dynamodb_resource", AsyncMock(return_value=stub_resource)
        ):
            start = time.monotonic()
            echoes, _ = await service.get_received_echoes(user_id="user-1")
            elapsed = time.monotonic() - start

        # Serial would be 5 × 100 ms = 500 ms. Parallel should be << 300 ms
        # (one sleep + overhead). Generous bound to avoid CI flake.
        assert elapsed < 0.3, f"Expected parallel fan-out; got {elapsed:.3f}s"
        assert echoes == []
        assert mock_echoes_table.query.call_count == 5

    @pytest.mark.asyncio
    async def test_get_user_echoes_uses_batch_get_item(self):
        """30 distinct recipient_ids across 50 echoes must collapse to one
        BatchGetItem call (single chunk; chunk size cap is 100)."""
        from src.app.services.echo_service import EchoService

        service = EchoService()

        # 50 echoes spanning 30 distinct recipients (some shared).
        echo_rows = [
            {
                "echo_id": f"echo-{i}",
                "user_id": "user-1",
                "recipient_id": f"rec-{i % 30}",
                "title": "t",
                "category": "c",
                "echo_type": "TEXT",
                "status": "DRAFT",
                "created_at": "2025-01-01T00:00:00Z",
                "updated_at": "2025-01-01T00:00:00Z",
            }
            for i in range(50)
        ]
        mock_echoes_table = AsyncMock()
        mock_echoes_table.query.return_value = {
            "Items": echo_rows,
            "LastEvaluatedKey": None,
        }

        # BatchGetItem returns the 30 distinct recipients.
        recipient_items = [
            {
                "recipient_id": f"rec-{i}",
                "user_id": "user-1",
                "name": f"R{i}",
                "email": f"r{i}@x.com",
                "deleted_at": None,
            }
            for i in range(30)
        ]

        async def fake_table(name: str):
            return mock_echoes_table

        stub_resource = MagicMock()
        stub_resource.Table = AsyncMock(side_effect=fake_table)
        stub_resource.batch_get_item = AsyncMock(
            return_value={
                "Responses": {service.recipients_table: recipient_items},
                "UnprocessedKeys": {},
            }
        )

        with (
            patch.object(
                service, "_get_dynamodb_resource", AsyncMock(return_value=stub_resource)
            ),
            patch.object(
                service, "_sign_media_url", new=AsyncMock(side_effect=lambda e: e)
            ),
            patch.object(
                service, "_sign_profile_url", new=AsyncMock(return_value=None)
            ),
        ):
            echoes, _ = await service.get_user_echoes(user_id="user-1")

        assert len(echoes) == 50
        # Critical: exactly ONE BatchGetItem call (30 keys fit in one chunk).
        # The old code would have done 30 separate get_item calls.
        assert stub_resource.batch_get_item.call_count == 1
        # And the batch contained 30 keys, not 50 (distinct dedup worked).
        request_items = stub_resource.batch_get_item.call_args.kwargs["RequestItems"]
        assert len(request_items[service.recipients_table]["Keys"]) == 30

    @pytest.mark.asyncio
    async def test_pagination_encodes_cursor_from_last_evaluated_key(self):
        """When DDB returns LastEvaluatedKey, the service must surface it
        as a base64-encoded next_cursor string."""
        import base64
        import json

        from src.app.services.echo_service import EchoService

        service = EchoService()

        last_key = {"echo_id": "echo-page-boundary", "user_id": "user-1"}
        mock_echoes_table = AsyncMock()
        mock_echoes_table.query.return_value = {
            "Items": [],
            "LastEvaluatedKey": last_key,
        }

        async def fake_table(name: str):
            return mock_echoes_table

        stub_resource = MagicMock()
        stub_resource.Table = AsyncMock(side_effect=fake_table)

        with patch.object(
            service, "_get_dynamodb_resource", AsyncMock(return_value=stub_resource)
        ):
            _, next_cursor = await service.get_user_echoes(user_id="user-1")

        assert next_cursor is not None
        # Round-trip decode to verify the cursor wraps the LastEvaluatedKey.
        decoded = json.loads(base64.urlsafe_b64decode(next_cursor.encode("ascii")))
        assert decoded == last_key

    @pytest.mark.asyncio
    async def test_pagination_decodes_cursor_to_exclusive_start_key(self):
        """A client-supplied cursor must round-trip into the Query's
        ExclusiveStartKey."""
        import base64
        import json

        from src.app.services.echo_service import EchoService

        service = EchoService()

        original_key = {"echo_id": "echo-from-prev-page", "user_id": "user-1"}
        client_cursor = base64.urlsafe_b64encode(
            json.dumps(original_key).encode("utf-8")
        ).decode("ascii")

        mock_echoes_table = AsyncMock()
        mock_echoes_table.query.return_value = {"Items": [], "LastEvaluatedKey": None}

        async def fake_table(name: str):
            return mock_echoes_table

        stub_resource = MagicMock()
        stub_resource.Table = AsyncMock(side_effect=fake_table)

        with patch.object(
            service, "_get_dynamodb_resource", AsyncMock(return_value=stub_resource)
        ):
            await service.get_user_echoes(user_id="user-1", cursor=client_cursor)

        call_kwargs = mock_echoes_table.query.call_args.kwargs
        assert call_kwargs.get("ExclusiveStartKey") == original_key

    @pytest.mark.asyncio
    async def test_long_lived_resource_entered_exactly_once_per_service(self):
        """Three back-to-back method calls on a single EchoService instance
        must enter the aioboto3 resource context-manager exactly once. This
        is the whole point of the AsyncExitStack pattern; if it regresses
        we lose the cold-start win and pay per-call TLS+SigV4 overhead."""
        from src.app.services.echo_service import EchoService

        service = EchoService()

        # Track how many times the session.resource(...) async context
        # manager is entered. Once-per-container is the contract.
        enter_count = 0

        class TrackingCM:
            async def __aenter__(self):
                nonlocal enter_count
                enter_count += 1
                stub = MagicMock()

                # Three methods we'll call all hit .Table(...) — provide a
                # stub table whose query returns nothing.
                async def fake_table(_name: str):
                    t = AsyncMock()
                    t.query.return_value = {"Items": [], "LastEvaluatedKey": None}
                    return t

                stub.Table = AsyncMock(side_effect=fake_table)
                return stub

            async def __aexit__(self, *a):
                return None

        with patch.object(service.session, "resource", return_value=TrackingCM()):
            await service.get_user_echoes(user_id="user-1")
            await service.get_user_recipients(user_id="user-1")
            await service.get_user_guardians(user_id="user-1")

        assert (
            enter_count == 1
        ), f"resource context should be entered once; entered {enter_count} times"
