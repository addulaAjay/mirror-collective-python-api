"""Pure item transforms for the tester migration (prod -> staging).

A tester's items embed their Cognito sub in keys AND inside values (S3 keys
in media URLs, recipient_user_id), and URLs embed the prod bucket name. Every
string is rewritten; links to prod users who are NOT migrating are dropped
where that is safe and block the user everywhere else.
"""

from decimal import Decimal

import pytest

from scripts.tester_migration.transform import (
    ForeignLinkError,
    hold_unreleased_echo,
    is_expired,
    remove_foreign_links,
    rewrite,
)

OLD = "11111111-1111-1111-1111-111111111111"
NEW = "99999999-9999-9999-9999-999999999999"
OTHER_TESTER_OLD = "22222222-2222-2222-2222-222222222222"
OTHER_TESTER_NEW = "88888888-8888-8888-8888-888888888888"
REAL_USER = "33333333-3333-3333-3333-333333333333"
PROD_BUCKET = "mirror-collective-vault-storage-production-v2"
STAGING_BUCKET = "mirror-collective-vault-storage-staging"

REPLACEMENTS = {
    OLD: NEW,
    OTHER_TESTER_OLD: OTHER_TESTER_NEW,
    PROD_BUCKET: STAGING_BUCKET,
}


def test_rewrites_keys_nested_values_lists_and_sets():
    item = {
        "user_id": OLD,
        "media_url": f"https://{PROD_BUCKET}.s3.amazonaws.com/echoes/{OLD}/e1/a.mp4",
        "attachments": [{"thumb_url": f"https://{PROD_BUCKET}/echoes/{OLD}/t.jpg"}],
        "recipient": {"recipient_user_id": OTHER_TESTER_OLD},
        "tags": {"a", OLD},
        "size": Decimal("12"),
        "flag": True,
        "nothing": None,
    }
    out = rewrite(item, REPLACEMENTS)
    assert out["user_id"] == NEW
    assert out["media_url"] == (
        f"https://{STAGING_BUCKET}.s3.amazonaws.com/echoes/{NEW}/e1/a.mp4"
    )
    assert out["attachments"][0]["thumb_url"] == (
        f"https://{STAGING_BUCKET}/echoes/{NEW}/t.jpg"
    )
    assert out["recipient"]["recipient_user_id"] == OTHER_TESTER_NEW
    assert out["tags"] == {"a", NEW}
    assert out["size"] == Decimal("12")
    assert out["flag"] is True and out["nothing"] is None


def test_rewrite_does_not_mutate_its_input():
    item = {"user_id": OLD, "nested": {"x": [OLD]}}
    rewrite(item, REPLACEMENTS)
    assert item == {"user_id": OLD, "nested": {"x": [OLD]}}


def test_link_to_a_real_user_is_dropped_where_safe():
    item = {
        "user_id": NEW,
        "recipient_user_id": REAL_USER,
        "recipient": {"recipient_user_id": REAL_USER, "name": "Mom"},
    }
    out, dropped = remove_foreign_links(item, frozenset({REAL_USER}))
    assert "recipient_user_id" not in out
    assert out["recipient"] == {"name": "Mom"}
    assert sorted(dropped) == ["recipient.recipient_user_id", "recipient_user_id"]
    # input untouched
    assert item["recipient_user_id"] == REAL_USER


def test_link_to_a_real_user_anywhere_else_blocks():
    item = {"user_id": NEW, "shared_by": REAL_USER}
    with pytest.raises(ForeignLinkError, match="shared_by"):
        remove_foreign_links(item, frozenset({REAL_USER}))


def test_real_user_id_embedded_in_a_url_blocks():
    item = {"media_url": f"https://b/echoes/{REAL_USER}/x.jpg"}
    with pytest.raises(ForeignLinkError, match="media_url"):
        remove_foreign_links(item, frozenset({REAL_USER}))


def test_no_foreign_links_is_a_no_op():
    item = {"user_id": NEW, "list": [{"a": "b"}]}
    out, dropped = remove_foreign_links(item, frozenset({REAL_USER}))
    assert out == item and dropped == []


def test_real_users_profile_picture_url_is_dropped():
    item = {
        "recipient": {
            "profile_image_url": f"https://b/profiles/{REAL_USER}/p.jpg",
            "name": "Mom",
        },
        "profile_image_url": f"https://b/profiles/{NEW}/me.jpg",
    }
    out, dropped = remove_foreign_links(item, frozenset({REAL_USER}))
    assert out["recipient"] == {"name": "Mom"}
    assert out["profile_image_url"].endswith(f"{NEW}/me.jpg")  # own picture kept
    assert dropped == ["recipient.profile_image_url"]


@pytest.mark.parametrize("status", ["DRAFT", "LOCKED"])
def test_unreleased_echo_loses_its_recipient(status):
    echo = {"echo_id": "e", "status": status, "recipient_id": "r", "recipient": {}}
    held, was_held = hold_unreleased_echo(echo)
    assert was_held and held == {"echo_id": "e", "status": status}
    assert echo["recipient_id"] == "r"  # input untouched


def test_released_echo_and_recipientless_draft_are_kept():
    released = {"echo_id": "e", "status": "RELEASED", "recipient_id": "r"}
    assert hold_unreleased_echo(released) == (released, False)
    draft = {"echo_id": "e", "status": "DRAFT"}
    assert hold_unreleased_echo(draft) == (draft, False)


@pytest.mark.parametrize(
    "item,expired",
    [
        ({}, False),
        ({"ttl": Decimal(99)}, True),
        ({"ttl": Decimal(101)}, False),
        ({"ttl": "junk"}, False),
    ],
)
def test_is_expired(item, expired):
    assert is_expired(item, 100) is expired
