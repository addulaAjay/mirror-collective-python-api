"""Reflection Room V1 practice recommendation routes (legacy).

Routes:
  POST /echo/recommend-practice      — V1, reads mc_echo_loop_state; replaced by
                                       the rr-1.1 snapshot-based recommender (B7)
  POST /dev/echo/loop-state          — dev-only QA seeder for the V1 recommender

GET /echo/snapshot moved to ``echo_snapshot_routes.py`` (rr-1.1 contract).

Filename ``echo_v1_routes.py`` avoids colliding with the existing
``echo_routes.py`` (Echo Vault). Mounted at ``/api`` prefix in handler.py.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, confloat, conint

from ..core.security import get_current_user
from ..models.echo_loop_state import EchoLoopState
from ..repositories.echo_loop_state_repo import EchoLoopStateRepo
from ..repositories.practice_completion_repo import PracticeCompletionRepo
from ..repositories.reflection_session_repo import ReflectionSessionRepo
from ..repositories.user_personalization_repo import UserPersonalizationRepo
from ..services.echo.snapshot_service import V1_SUPPORTED_LOOPS
from ..services.practice.recommender import recommend
from ..services.telemetry.reflection_events import TelemetryEmitter, get_default_emitter

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Echo Snapshot V1"])


# ============================================================
# Pydantic models (spec §5.2)
# ============================================================


LoopId = Literal[
    "pressure",
    "overwhelm",
    "grief",
    "self_silencing",
    "agency",
    "transition",
]
ToneState = Literal["rising", "steady", "softening"]
IntensityLabel = Literal["High", "Medium", "Low"]


# ============================================================
# Practice recommendation models (spec §5.2, §6.3)
# ============================================================


PracticeType = Literal["breath", "somatic", "cognitive", "action", "reflection"]
RecommendSurface = Literal["echo_signature", "mirror_moment", "chat"]


class RecommendPracticeRequest(BaseModel):
    session_id: str
    selected_loop: Optional[LoopId] = None
    surface: RecommendSurface = "echo_signature"


class PatternInfoOut(BaseModel):
    loop_id: LoopId
    strength: confloat(ge=0.0, le=1.0)
    trend: ToneState
    last_seen: str


class PracticePayloadOut(BaseModel):
    id: str
    title: str
    type: PracticeType
    duration_sec: conint(ge=0)
    steps: List[str]


class RecommendPracticeResponse(BaseModel):
    pattern: PatternInfoOut
    practice: PracticePayloadOut
    rule_id: str
    private_mode_active: bool = False


# ============================================================
# Dev-only seeding payload
# ============================================================


class DevLoopStateRow(BaseModel):
    """Single row in the dev seeder payload — mirrors EchoLoopState fields."""

    loop_id: LoopId
    tone_state: ToneState
    intensity_score: confloat(ge=0.0, le=1.0)
    intensity_label: Optional[IntensityLabel] = None
    last_seen: Optional[str] = None
    recently_changed: bool = True
    narrative_stage: Optional[str] = None


class DevSeedRequest(BaseModel):
    """Replaces the user's full loop-state set with the supplied rows."""

    loops: List[DevLoopStateRow]


# ============================================================
# Dependency injection
# ============================================================


def get_reflection_session_repo() -> ReflectionSessionRepo:
    return ReflectionSessionRepo()


def get_echo_loop_state_repo() -> EchoLoopStateRepo:
    return EchoLoopStateRepo()


def get_practice_completion_repo() -> PracticeCompletionRepo:
    return PracticeCompletionRepo()


def get_user_personalization_repo() -> UserPersonalizationRepo:
    return UserPersonalizationRepo()


def get_telemetry_emitter() -> TelemetryEmitter:
    return get_default_emitter()


# ============================================================
# Helpers
# ============================================================


def _is_production() -> bool:
    """Spec §8.3 dev-endpoint gate. Anything other than 'production' enables it."""
    return os.getenv("ENVIRONMENT", "development").lower() == "production"


def _label_from_score(score: float) -> str:
    if score >= 0.66:
        return "High"
    if score >= 0.33:
        return "Medium"
    return "Low"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


# ============================================================
# POST /dev/echo/loop-state — dev-only QA seeding (spec §8.3)
# ============================================================


@router.post(
    "/dev/echo/loop-state",
    response_model=Dict[str, Any],
    summary="(Dev only) Seed loop state for QA",
    description=(
        "Replaces the user's full loop_state set. Returns 404 in production "
        "(``ENVIRONMENT=production``). Use case: FE / QA needs to test all "
        "(loop × tone) combinations without rigging quiz inputs."
    ),
)
async def dev_seed_loop_state(
    request: DevSeedRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
    loop_states: EchoLoopStateRepo = Depends(get_echo_loop_state_repo),
):
    """Replace the user's full loop_state set. Disabled in production.

    Use case: FE / QA needs to test all (loop × tone) combinations without
    rigging the quiz inputs. The endpoint wipes existing rows and writes the
    supplied ones; loop_id values must be in the V1 supported set.
    """
    if _is_production():
        raise HTTPException(status_code=404, detail="not found")

    user_id = current_user.get("id") or current_user.get("sub")
    if not user_id:
        raise HTTPException(status_code=401, detail="missing user id in claims")

    now_iso = _now_iso()
    states: List[EchoLoopState] = []
    for row in request.loops:
        if row.loop_id not in V1_SUPPORTED_LOOPS:
            raise HTTPException(
                status_code=400, detail=f"loop_id '{row.loop_id}' not supported"
            )
        states.append(
            EchoLoopState(
                user_id=user_id,
                loop_id=row.loop_id,
                tone_state=row.tone_state,
                intensity_score=float(row.intensity_score),
                intensity_label=row.intensity_label
                or _label_from_score(float(row.intensity_score)),
                last_seen=row.last_seen or now_iso,
                recently_changed=row.recently_changed,
                narrative_stage=row.narrative_stage,
                updated_at=now_iso,
            )
        )

    await loop_states.delete_for_user(user_id)
    if states:
        await loop_states.upsert_many(states)

    return {
        "success": True,
        "data": {"seeded": len(states), "user_id": user_id},
        "message": "Loop state seeded for development",
    }


# ============================================================
# POST /echo/recommend-practice (spec §6.3)
# ============================================================


@router.post(
    "/echo/recommend-practice",
    response_model=Dict[str, Any],
    summary="Recommend a practice for an active loop",
    description=(
        "Returns one ranked 1–2 minute practice (spec §6.3). With V1 default "
        "fallback_enabled=true, callers see at most:\n\n"
        "* 200 — practice payload\n"
        "* 400 LOOP_NOT_SUPPORTED — selected_loop outside V1 set\n"
        "* 404 NO_ACTIVE_LOOPS — selected_loop=null and nothing active\n"
        "* 409 FALLBACK_ON_COOLDOWN — Retry-After header included"
    ),
)
async def recommend_practice(
    request: RecommendPracticeRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
    sessions: ReflectionSessionRepo = Depends(get_reflection_session_repo),
    loop_states: EchoLoopStateRepo = Depends(get_echo_loop_state_repo),
    completions: PracticeCompletionRepo = Depends(get_practice_completion_repo),
    prefs: UserPersonalizationRepo = Depends(get_user_personalization_repo),
):
    """Return one ranked 1-2 minute practice for an active loop."""
    user_id = current_user.get("id") or current_user.get("sub")
    if not user_id:
        raise HTTPException(status_code=401, detail="missing user id in claims")

    # AllCandidatesFiltered + FallbackOnCooldown propagate to the central
    # error handler, which emits the envelope with errorCode + Retry-After
    # header automatically (see error_handlers.py).
    result = await recommend(
        user_id=user_id,
        session_id=request.session_id,
        selected_loop=request.selected_loop,
        surface=request.surface,
        sessions_repo=sessions,
        loop_state_repo=loop_states,
        completions_repo=completions,
        prefs_repo=prefs,
    )

    response_body = RecommendPracticeResponse(
        pattern=PatternInfoOut(
            loop_id=result.pattern.loop_id,
            strength=result.pattern.strength,
            trend=result.pattern.trend,
            last_seen=result.pattern.last_seen,
        ),
        practice=PracticePayloadOut(
            id=result.practice.id,
            title=result.practice.title,
            type=result.practice.type,
            duration_sec=result.practice.duration_sec,
            steps=list(result.practice.steps),
        ),
        rule_id=result.rule_id,
        private_mode_active=result.private_mode_active,
    )
    return {
        "success": True,
        "data": response_body.model_dump(),
        "message": "Practice recommended successfully",
    }
