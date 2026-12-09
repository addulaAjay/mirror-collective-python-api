"""Refuse Reflection Room requests from a deleted account (handoff §14).

Account deletion writes the account's ``~erased`` marker on the request path
and deletes the rows in a background job (services/account_erasure.py).
Access tokens are verified locally and stay valid for up to an hour after
the Cognito user is gone, so every Reflection Room router depends on
``reject_erased_account``: a marked account gets 401 before any handler runs,
which keeps its data unreadable and stops reads (GET /echo/snapshot
publishes) or writes from recreating rows the job removes.

One strongly consistent single-key read per request. If it fails the request
fails (closed): the routes behind it read the same database anyway.
"""

from __future__ import annotations

from typing import Any, Dict

from fastapi import Depends

from ..core.exceptions import AuthenticationError
from ..core.security import get_current_user
from ..repositories.pattern_observation_repo import PatternObservationRepo


def _marker_repo() -> PatternObservationRepo:
    return PatternObservationRepo()


async def is_account_erased(user_id: str) -> bool:
    return await _marker_repo().is_user_erased(user_id)


async def reject_erased_account(
    current_user: Dict[str, Any] = Depends(get_current_user),
) -> None:
    user_id = current_user.get("id") or current_user.get("sub")
    if not user_id:
        return  # the route itself answers 401 for a missing identity
    if await is_account_erased(user_id):
        raise AuthenticationError("This account has been deleted")
