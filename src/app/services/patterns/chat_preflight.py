"""rr-1.1 patterns for the MirrorGPT chat preflight (issue 4).

Chat sees only patterns derived from the user's own words: the published
rr-1.1 snapshot pointer, never the V1 quiz-seeded loop-state table.

This sits on the chat hot path, so it is the cheapest read there is: one
GetItem of the ``current`` pointer (full payload inline), bounded by a timeout,
with no rebuild or publish. Any failure or timeout fails open to "no patterns";
the caller then omits the pattern section entirely, which is never rendered as
a claim of calm (handoff §14).

The pointer is only rebuilt when GET /echo/snapshot or the pipeline reads it,
so a family whose last evidence passed ``freshness_days`` since the last
publish is dropped here, exactly as the builder would omit it (handoff §5).

Deleted evidence: this reader never rebuilds, so it depends on evidence
deletion hiding the pointer. That lands in #191 (feat/rr-capture-pipeline):
conversation deletion calls ``PatternSnapshotRepo.invalidate``, after which
``get_current`` returns None until GET /echo/snapshot republishes, and this
function returns [] (a missing pointer is already the "no snapshot" case).
Until #191 merges, a conversation delete can leave chat reading patterns from
the last published snapshot.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import List, Optional

from ...repositories.pattern_snapshot_repo import PatternSnapshotRepo
from .config import load_scoring_config
from .contract import LoopV11

logger = logging.getLogger(__name__)


async def load_chat_patterns(
    user_id: str,
    *,
    limit: int,
    timeout_s: float,
    now: Optional[datetime] = None,
    snapshots: Optional[PatternSnapshotRepo] = None,
) -> List[LoopV11]:
    """Active rr-1.1 loops for chat, in snapshot rank order, capped at ``limit``.

    Never raises: returns [] on no snapshot, a non-ready status, a read error
    or a timeout.
    """
    if limit <= 0:
        return []
    try:
        repo = snapshots or PatternSnapshotRepo()
        stored = await asyncio.wait_for(repo.get_current(user_id), timeout_s)
        if stored is None or stored.snapshot.status != "ready":
            return []
        cutoff = (now or datetime.now(timezone.utc)) - timedelta(
            days=load_scoring_config().freshness_days
        )
        fresh = [lp for lp in stored.snapshot.loops if lp.last_seen >= cutoff]
        return fresh[:limit]
    except asyncio.TimeoutError:
        logger.warning("preflight: rr-1.1 snapshot read timed out for %s", user_id)
        return []
    except Exception as exc:  # noqa: BLE001 — never break chat
        logger.warning(
            "preflight: rr-1.1 snapshot read failed for %s: %s", user_id, exc
        )
        return []
