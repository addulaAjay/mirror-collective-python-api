"""Reflection Room V1 practice recommendation routes (legacy).

No routes remain here; the router and its dependency providers are kept
for existing imports.

POST /echo/recommend-practice is now the rr-1.1 snapshot-based recommender in
``practice_routes.py``.

The dev-only loop-state seeder (POST /dev/echo/loop-state) was removed: its
gate read ENVIRONMENT, which the deployed stack never sets, and rr-1.1 loop
data comes only from the user's own chat.

GET /echo/snapshot moved to ``echo_snapshot_routes.py`` (rr-1.1 contract).

Filename ``echo_v1_routes.py`` avoids colliding with the existing
``echo_routes.py`` (Echo Vault). Mounted at ``/api`` prefix in handler.py.
"""

from __future__ import annotations

import logging
from typing import List, Literal, Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel, confloat, conint

from ..repositories.echo_loop_state_repo import EchoLoopStateRepo
from ..repositories.practice_completion_repo import PracticeCompletionRepo
from ..repositories.reflection_session_repo import ReflectionSessionRepo
from ..repositories.user_personalization_repo import UserPersonalizationRepo
from ..services.telemetry.reflection_events import TelemetryEmitter, get_default_emitter
from .erasure_gate import reject_erased_account

logger = logging.getLogger(__name__)

# A deleted account's token still verifies for up to an hour; refuse it
# before any handler reads or writes its data (handoff §14).
router = APIRouter(
    tags=["Echo Snapshot V1"], dependencies=[Depends(reject_erased_account)]
)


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
