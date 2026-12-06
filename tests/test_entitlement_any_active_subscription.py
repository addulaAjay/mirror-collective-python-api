"""Entitlement when a user holds more than one subscription record.

_paid_subscription_lapsed consulted exactly one record: the id in
profile.primary_subscription_id. That pointer is overwritten by whichever
purchase was processed most recently, which is not necessarily the one
granting access.

Production, 2026-12-06. Stacey Finster held two:

    2000001216331722  expired  expiry 2026-12-03  auto_renew False
    220003591613480   active   expiry 2027-10-03  auto_renew True

Her profile pointed at the first. She was refused every Echo Vault write —
saving an echo, editing a recipient — while holding a paid, auto-renewing
subscription good until October 2027.

Entitlement is a question about the user, not about one row. Any live
subscription grants access.
"""

from datetime import datetime, timedelta, timezone

from src.app.core.entitlements import _any_subscription_live

NOW = datetime(2026, 12, 6, tzinfo=timezone.utc)
PAST = (NOW - timedelta(days=3)).isoformat().replace("+00:00", "Z")
FUTURE = (NOW + timedelta(days=300)).isoformat().replace("+00:00", "Z")

EXPIRED = {
    "subscription_id": "2000001216331722",
    "status": "expired",
    "expiry_date": PAST,
    "auto_renew_enabled": False,
}
ACTIVE = {
    "subscription_id": "220003591613480",
    "status": "active",
    "expiry_date": FUTURE,
    "auto_renew_enabled": True,
}


class TestSeveralSubscriptions:
    def test_an_active_one_grants_access_even_beside_an_expired_one(self):
        assert _any_subscription_live([EXPIRED, ACTIVE], NOW) is True

    def test_order_does_not_matter(self):
        assert _any_subscription_live([ACTIVE, EXPIRED], NOW) is True

    def test_all_expired_means_no_access(self):
        other = {**EXPIRED, "subscription_id": "other"}

        assert _any_subscription_live([EXPIRED, other], NOW) is False


class TestSingleSubscription:
    def test_active_and_unexpired_is_live(self):
        assert _any_subscription_live([ACTIVE], NOW) is True

    def test_expired_is_not(self):
        assert _any_subscription_live([EXPIRED], NOW) is False

    def test_active_with_auto_renew_survives_a_stale_past_expiry(self):
        # A renewal webhook can arrive late; status+auto_renew is the signal
        # that the user is still paying. Pre-existing behaviour, kept.
        stale = {"status": "active", "auto_renew_enabled": True, "expiry_date": PAST}

        assert _any_subscription_live([stale], NOW) is True

    def test_a_future_expiry_alone_is_enough(self):
        # No status at all, but paid through a future date.
        assert _any_subscription_live([{"expiry_date": FUTURE}], NOW) is True


class TestFailsOpen:
    def test_no_records_is_not_a_lapse(self):
        # Absence of evidence must never lock out a real subscriber.
        assert _any_subscription_live([], NOW) is False

    def test_an_unparseable_expiry_does_not_crash(self):
        junk = {"status": "expired", "expiry_date": "not-a-date"}

        assert _any_subscription_live([junk], NOW) is False

    def test_a_record_with_no_fields_is_ignored(self):
        assert _any_subscription_live([{}, ACTIVE], NOW) is True
