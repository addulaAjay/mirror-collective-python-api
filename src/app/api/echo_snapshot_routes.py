"""GET /echo/snapshot — Reflection Room rr-1.1 (handoff V1.1 §7, §13, §14).

Replaces the V1 snapshot (``loop_id`` / ``tone_state`` read from quiz-seeded
``mc_echo_loop_state``) on the same path. The body is the bare rr-1.1
snapshot, not the ``{success, data}`` envelope: the app's strict parser reads
it at the top level, exactly as in contracts/rr-1.1/fixtures.

* Patterns come only from stored language evidence; a screen read creates no
  observation.
* No motif-session gate (§7): an expired or missing quiz session gives
  ``motif_session: null`` and the app routes to the quiz. ``loops: []`` is a
  valid success.
* The served snapshot is published, immutable and versioned (see
  services/patterns/snapshot_service.py).
* ``analysis_status`` is ``pending`` while the newest chat turn is queued and
  ``error`` when its extraction failed or timed out. The app's Retry is a
  re-read of this route: on ``error`` the newest source is re-enqueued
  (rate-limited, capped, idempotent; services/patterns/capture/recovery.py)
  and the response says ``pending``.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException

from ..core.security import get_current_user
from ..repositories.pattern_observation_repo import PatternObservationRepo
from ..repositories.pattern_snapshot_repo import PatternSnapshotRepo
from ..repositories.reflection_session_repo import ReflectionSessionRepo
from ..services.patterns.capture.enqueue import get_capture_enqueuer
from ..services.patterns.capture.recovery import AnalysisRecovery
from ..services.patterns.config import load_scoring_config
from ..services.patterns.contract import MotifSession
from ..services.patterns.snapshot_service import PatternSnapshotService
from ..services.reflection import session_lifecycle
from ..services.reflection.motif_mapper import to_handoff_motif_id
from ..services.telemetry.reflection_events import (
    EVENT_ECHO_SIGNATURE_VIEW,
    TelemetryEmitter,
    get_default_emitter,
    hash_user_id,
)
from .erasure_gate import reject_erased_account

logger = logging.getLogger(__name__)

# A deleted account's token still verifies for up to an hour; refuse it
# before any handler reads or writes its data (handoff §14).
router = APIRouter(
    tags=["Reflection Room rr-1.1"], dependencies=[Depends(reject_erased_account)]
)

Clock = Callable[[], datetime]


def get_pattern_snapshot_service() -> PatternSnapshotService:
    return PatternSnapshotService(
        PatternObservationRepo(), snapshots=PatternSnapshotRepo()
    )


def get_analysis_recovery() -> AnalysisRecovery:
    # Shares the process-wide enqueuer's switch cache and queue client.
    enqueuer = get_capture_enqueuer()
    return AnalysisRecovery(
        repo=PatternObservationRepo(),
        gate=enqueuer.gate,
        send=enqueuer.send,
        cfg=load_scoring_config(),
    )


def get_reflection_session_repo() -> ReflectionSessionRepo:
    return ReflectionSessionRepo()


def get_telemetry_emitter() -> TelemetryEmitter:
    return get_default_emitter()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def get_clock() -> Clock:
    return _utc_now


async def active_motif_session(
    user_id: str, sessions: ReflectionSessionRepo, now: datetime
) -> Optional[MotifSession]:
    """The user's motif session if it is still inside its 24h window."""
    latest = await sessions.get_latest_for_user(user_id)
    if latest is None or not session_lifecycle.is_active(latest, now):
        return None
    try:
        expires_at = session_lifecycle.parse_iso(latest.expires_at)
    except ValueError:
        logger.warning("motif session %s has invalid expires_at", latest.session_id)
        return None
    return MotifSession(
        id=latest.session_id,
        motif_id=to_handoff_motif_id(latest.motif_id),
        expires_at=expires_at,
    )


@router.get(
    "/echo/snapshot",
    response_model=None,
    summary="Current rr-1.1 pattern snapshot",
    description=(
        "Handoff V1.1 §7. One authenticated, immutable snapshot shared by Echo "
        "Signature, Echo Map and Mirror Moment. Statuses: ready, "
        "insufficient_evidence, stale; analysis_status complete | pending | "
        "error. Returns the bare snapshot object (no envelope)."
    ),
)
async def get_snapshot(
    current_user: Dict[str, Any] = Depends(get_current_user),
    service: PatternSnapshotService = Depends(get_pattern_snapshot_service),
    sessions: ReflectionSessionRepo = Depends(get_reflection_session_repo),
    telemetry: TelemetryEmitter = Depends(get_telemetry_emitter),
    clock: Clock = Depends(get_clock),
    recovery: AnalysisRecovery = Depends(get_analysis_recovery),
) -> Dict[str, Any]:
    user_id = current_user.get("id") or current_user.get("sub")
    if not user_id:
        raise HTTPException(status_code=401, detail="missing user id in claims")

    now = clock()
    motif = await active_motif_session(user_id, sessions, now)
    snapshot = await service.current(user_id, now=now, motif_session=motif)
    snapshot = await recovery.apply(user_id, snapshot, now)

    telemetry.emit(
        EVENT_ECHO_SIGNATURE_VIEW,
        user_hash=hash_user_id(user_id),
        loops_count=len(snapshot.loops),
        status=snapshot.status,
        analysis_status=snapshot.analysis_status,
        snapshot_id=snapshot.snapshot_id,
        motif_id=motif.motif_id if motif else "",
    )
    return snapshot.model_dump(mode="json")
