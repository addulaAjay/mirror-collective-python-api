"""Staging must not email real people.

Staging runs the same code as production, including echo-share emails to
recipients' real addresses. EMAIL_RECIPIENT_ALLOWLIST restricts delivery to
listed addresses / @domains. Unset (production) means no restriction.
"""

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.app.services.email_service import EmailService, recipient_allowed


def _mock_ses_cm(send_email: AsyncMock) -> MagicMock:
    ses = MagicMock()
    ses.send_email = send_email
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=ses)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm


@pytest.mark.parametrize(
    "allowlist,email,expected",
    [
        (None, "anyone@example.com", True),  # production: unset
        ("", "anyone@example.com", True),  # empty also means unrestricted
        ("@themirrorcollective.com", "a@themirrorcollective.com", True),
        ("@themirrorcollective.com", "a@example.com", False),
        ("@themirrorcollective.com", "a@evil-themirrorcollective.com", False),
        ("tester@gmail.com", "Tester@Gmail.com", True),  # case-insensitive
        ("tester@gmail.com", "other@gmail.com", False),
        (" @a.com , b@c.com ", "b@c.com", True),  # whitespace tolerated
        (" @a.com , b@c.com ", "x@a.com", True),
    ],
)
def test_recipient_allowed(monkeypatch, allowlist, email, expected):
    if allowlist is None:
        monkeypatch.delenv("EMAIL_RECIPIENT_ALLOWLIST", raising=False)
    else:
        monkeypatch.setenv("EMAIL_RECIPIENT_ALLOWLIST", allowlist)
    assert recipient_allowed(email) is expected


@pytest.mark.asyncio
async def test_blocked_recipient_is_not_sent_and_reports_success(monkeypatch, caplog):
    # Reports success so staging flows (echo share) carry on normally.
    monkeypatch.setenv("EMAIL_RECIPIENT_ALLOWLIST", "@themirrorcollective.com")
    service = EmailService()
    send = AsyncMock(return_value={"MessageId": "x"})

    with patch.object(service.session, "client", return_value=_mock_ses_cm(send)):
        with caplog.at_level(logging.INFO):
            ok = await service._send_email(
                to_email="real.person@example.com",
                subject="s",
                html_body="<p>h</p>",
                text_body="h",
            )

    assert ok is True
    send.assert_not_awaited()
    logs = " ".join(r.getMessage() for r in caplog.records)
    assert "suppressed" in logs.lower()
    assert "real.person@example.com" not in logs  # still masked


@pytest.mark.asyncio
async def test_allowed_recipient_is_sent(monkeypatch):
    monkeypatch.setenv("EMAIL_RECIPIENT_ALLOWLIST", "@themirrorcollective.com")
    service = EmailService()
    send = AsyncMock(return_value={"MessageId": "x"})

    with patch.object(service.session, "client", return_value=_mock_ses_cm(send)):
        ok = await service._send_email(
            to_email="qa@themirrorcollective.com",
            subject="s",
            html_body="<p>h</p>",
            text_body="h",
        )

    assert ok is True
    send.assert_awaited_once()
