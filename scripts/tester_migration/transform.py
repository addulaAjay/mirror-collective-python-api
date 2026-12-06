"""Pure, non-mutating item transforms for the tester migration."""

from typing import Any, FrozenSet, List, Mapping, Tuple

# Attributes that only *link* to another user (their id, or their profile
# picture URL) and can be removed without losing the item's own content: the
# app falls back to the recipient's email and a placeholder avatar.
DROPPABLE_LINKS: FrozenSet[str] = frozenset({"recipient_user_id", "profile_image_url"})


class ForeignLinkError(Exception):
    """An item references a production user who is not being migrated."""


def rewrite(value: Any, replacements: Mapping[str, str]) -> Any:
    """Return a copy with every substring replacement applied to every string.

    Attribute names are left alone; values in dicts, lists and sets are
    rewritten recursively. Non-string scalars are returned unchanged.
    """
    if isinstance(value, str):
        for old, new in replacements.items():
            value = value.replace(old, new)
        return value
    if isinstance(value, dict):
        return {k: rewrite(v, replacements) for k, v in value.items()}
    if isinstance(value, list):
        return [rewrite(v, replacements) for v in value]
    if isinstance(value, (set, frozenset)):
        return type(value)(rewrite(v, replacements) for v in value)
    return value


def remove_foreign_links(
    item: Mapping[str, Any], foreign: FrozenSet[str]
) -> Tuple[dict, List[str]]:
    """Drop droppable links to ``foreign`` users; raise on any other reference.

    Returns (new_item, dotted paths of dropped attributes).
    """
    dropped: List[str] = []
    return _strip(dict(item), foreign, "", dropped), dropped


def _strip(value: Any, foreign: FrozenSet[str], path: str, dropped: List[str]) -> Any:
    if isinstance(value, dict):
        out = {}
        for key, child in value.items():
            child_path = f"{path}.{key}" if path else key
            if key in DROPPABLE_LINKS and _mentions(child, foreign):
                dropped.append(child_path)
                continue
            out[key] = _strip(child, foreign, child_path, dropped)
        return out
    if isinstance(value, list):
        return [
            _strip(v, foreign, f"{path}[{i}]", dropped) for i, v in enumerate(value)
        ]
    if isinstance(value, (set, frozenset)):
        return type(value)(_strip(v, foreign, path, dropped) for v in value)
    if isinstance(value, str) and any(sub in value for sub in foreign):
        raise ForeignLinkError(f"{path} references a user who is not migrating")
    return value


def _mentions(value: Any, foreign: FrozenSet[str]) -> bool:
    return isinstance(value, str) and any(sub in value for sub in foreign)


# Attributes that let staging's hourly release job send an unreleased echo.
_RELEASE_TARGETS = ("recipient_id", "recipient")
_RELEASED = "RELEASED"


def hold_unreleased_echo(echo: Mapping[str, Any]) -> Tuple[dict, bool]:
    """Strip the recipient from an echo that prod has not released yet.

    Staging's scheduler releases any DRAFT echo with a recipient whose
    release_date has passed (or that looks stranded), and staging emails real
    addresses. Without its recipient an echo cannot be released, so the copy
    can never deliver a second time what prod will deliver. The tester can
    re-pick a recipient in the beta app. Returns (new_echo, was_held).
    """
    if echo.get("status") == _RELEASED or not any(k in echo for k in _RELEASE_TARGETS):
        return dict(echo), False
    return {k: v for k, v in echo.items() if k not in _RELEASE_TARGETS}, True


def is_expired(item: Mapping[str, Any], now_epoch: int) -> bool:
    """True if DynamoDB TTL would delete this item (numeric ``ttl`` in the past)."""
    ttl = item.get("ttl")
    try:
        return ttl is not None and int(ttl) <= now_epoch
    except (TypeError, ValueError):
        return False
