"""Session lifetime + timezone helpers for Reflection Room (spec §3.1, §6.1, §8.3).

A motif session expires 24 hours after assignment (handoff V1.1 §8). Reusing an
active session (same answers) does not slide ``expires_at`` forward; a retake
with different answers is a new assignment and starts its own window. The
user's IANA timezone is still captured on the session for display/analytics.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ...models.reflection_session import ReflectionSession

logger = logging.getLogger(__name__)

DEFAULT_TZ_FALLBACK = "America/New_York"
SESSION_WINDOW = timedelta(hours=24)  # handoff V1.1 §8


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    """Render a UTC datetime as ISO 8601 with ``Z`` suffix."""
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_iso(s: str) -> datetime:
    """Parse an ISO 8601 string, tolerating the ``Z`` suffix."""
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def resolve_user_tz(header_tz: Optional[str]) -> str:
    """Tz resolution order (V1 reduced, see spec §6.1):
      1. ``X-User-Timezone`` header if present and valid IANA name
      2. Default from env ``REFLECTION_DEFAULT_USER_TZ`` (or hard fallback)

    The user-record fallback (spec step 2) is deferred — UserProfile has no tz
    field yet. Track in V2.
    """
    if header_tz:
        try:
            ZoneInfo(header_tz)
            return header_tz
        except ZoneInfoNotFoundError:
            logger.warning(f"Invalid X-User-Timezone header value: {header_tz!r}")
    return os.getenv("REFLECTION_DEFAULT_USER_TZ", DEFAULT_TZ_FALLBACK)


def compute_session_window(
    user_tz: str, now: Optional[datetime] = None
) -> tuple[str, str, int]:
    """Return ``(created_at_iso, expires_at_iso, ttl_epoch_30d)`` for a new session.

    ``user_tz`` is accepted for call-site symmetry; the 24h window does not
    depend on it.

    ``ttl_epoch_30d`` is for DDB TTL storage cleanup only; app-level "active"
    checks use ``expires_at`` (per spec §3.1 note).
    """
    n = now or now_utc()
    expires_at = n + SESSION_WINDOW
    ttl_epoch = int((n + timedelta(days=30)).timestamp())
    return iso(n), iso(expires_at), ttl_epoch


def is_active(session: ReflectionSession, now: Optional[datetime] = None) -> bool:
    """True if the session's 24h window has not ended."""
    if not session or not session.expires_at:
        return False
    n = now or now_utc()
    try:
        return n < parse_iso(session.expires_at)
    except ValueError:
        logger.warning(f"Could not parse session.expires_at={session.expires_at!r}")
        return False
