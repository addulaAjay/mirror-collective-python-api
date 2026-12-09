"""Remove derived pattern evidence when the user deletes its source (§14).

Called from the deletion paths that exist today: account deletion and
ConversationService.delete_conversation. Chat has no single-message edit or
delete yet; when one is added it should call ``erase_conversation_evidence``
with the one message (or enqueue a new source version for an edit).

Both helpers write tombstones (see PatternObservationRepo) so a result still
in the queue cannot bring the evidence back, then invalidate the user's
published snapshot pointer (PatternSnapshotRepo.invalidate) so readers that
use it without rebuilding (the chat preflight) stop showing patterns from the
deleted evidence at once; the next GET /echo/snapshot republishes. The
pointer is invalidated even if removing the evidence failed: hiding patterns
is always safe, serving deleted ones is not.

They never raise: the user's deletion must not fail because derived data
could not be removed. A failure is logged at ERROR with the ids needed to
finish the job out of band.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Iterable, List, Optional

from ....repositories.pattern_observation_repo import PatternObservationRepo
from ....repositories.pattern_snapshot_repo import PatternSnapshotRepo
from .message import parse_message_ts

logger = logging.getLogger(__name__)

RepoFactory = Callable[[], Any]


async def invalidate_published_snapshot(
    user_id: str, *, snapshots_factory: Optional[RepoFactory] = None
) -> bool:
    """Hide the user's published snapshot until it is rebuilt. Never raises."""
    try:
        await (snapshots_factory or PatternSnapshotRepo)().invalidate(user_id)
    except Exception as exc:  # noqa: BLE001 — must not fail the deletion
        logger.error(
            "pattern snapshot invalidation failed: user_id=%s error_type=%s. "
            "Chat may show deleted patterns until GET /echo/snapshot rebuilds.",
            user_id,
            type(exc).__name__,
        )
        return False
    return True


async def erase_user_evidence(
    user_id: str,
    *,
    repo_factory: Optional[RepoFactory] = None,
    snapshots_factory: Optional[RepoFactory] = None,
) -> bool:
    erased = await _erase_user_rows(user_id, repo_factory)
    invalidated = await invalidate_published_snapshot(
        user_id, snapshots_factory=snapshots_factory
    )
    return erased and invalidated


async def _erase_user_rows(user_id: str, repo_factory: Optional[RepoFactory]) -> bool:
    try:
        repo = (repo_factory or PatternObservationRepo)()
        removed = await repo.erase_user(user_id)
    except Exception as exc:  # noqa: BLE001 — must not fail account deletion
        logger.error(
            "pattern evidence erasure failed: user_id=%s scope=account "
            "error_type=%s. Remove this user's rows from the pattern "
            "observations table out of band.",
            user_id,
            type(exc).__name__,
        )
        return False
    logger.info("pattern evidence erased: user_id=%s rows=%d", user_id, removed)
    return True


async def erase_conversation_evidence(
    user_id: str,
    messages: Iterable[Any],
    *,
    repo_factory: Optional[RepoFactory] = None,
    snapshots_factory: Optional[RepoFactory] = None,
) -> bool:
    """``messages``: objects with ``role``, ``message_id`` and ``timestamp``."""
    user_turns = [m for m in messages if getattr(m, "role", None) == "user"]
    if not user_turns:
        return True
    erased = await _erase_turns(user_id, user_turns, repo_factory)
    invalidated = await invalidate_published_snapshot(
        user_id, snapshots_factory=snapshots_factory
    )
    return erased and invalidated


async def _erase_turns(
    user_id: str, user_turns: List[Any], repo_factory: Optional[RepoFactory]
) -> bool:
    """Delete each user turn's derived evidence. Never raises."""
    removed = 0
    try:
        repo = (repo_factory or PatternObservationRepo)()
        for m in user_turns:
            removed += await repo.delete_source(
                user_id, parse_message_ts(m.timestamp), m.message_id
            )
    except Exception as exc:  # noqa: BLE001 — must not fail the deletion
        logger.error(
            "pattern evidence erasure failed: user_id=%s scope=conversation "
            "sources=%s error_type=%s",
            user_id,
            [m.message_id for m in user_turns],
            type(exc).__name__,
        )
        return False
    logger.info(
        "pattern evidence erased: user_id=%s sources=%d observations=%d",
        user_id,
        len(user_turns),
        removed,
    )
    return True
