"""Reflection Room rr-1.1 practice routes (handoff V1.1 §11–§14).

Routes (mounted at ``/api``):
  POST  /echo/recommend-practice                      one practice for a family
  POST  /practice/complete                            idempotent completion
  PATCH /practice/completions/{completion_id}/feedback  helpful true|false|null
  PATCH /practice/complete/{completion_id}/helpful    legacy alias of feedback

Bodies are bare JSON (no ``{success, data}`` envelope): the app reads them at
the top level (src/features/reflection-room/v11/client.ts). Typed failures
are ``{error, message, next_eligible_at}`` with ``error`` one of
``stale_snapshot``, ``no_eligible_practice`` (the codes
the app branches on) or another stable snake_case code. ``write_in_progress``
(409, Retry-After: 1) means a concurrent request with the same idempotency key
is mid-write: retry with the same key; the action is not lost.
``cooldown_active`` is no longer raised (practices are repeatable without
limit) but stays in the app's known codes for older builds.

Practice fixtures shared with the app mock: contracts/rr-1.1/fixtures/practice.

These replace the V1 routes on the same paths. Reflection Room has no real
users yet, so older app builds' V1 practice screens stop working; accepted.
Completions and votes never change loop scores (handoff §5).
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Literal, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Path
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StringConstraints
from typing_extensions import Annotated

from ..core.idempotency import MAX_CLIENT_KEY_LEN
from ..core.security import get_current_user
from ..models.practice_record import Completion, Recommendation, to_iso
from ..repositories.pattern_observation_repo import PatternObservationRepo
from ..repositories.pattern_snapshot_repo import PatternSnapshotRepo
from ..repositories.practice_completion_repo import PracticeCompletionRepo
from ..repositories.practice_record_repo import PracticeRecordRepo
from ..repositories.user_personalization_repo import UserPersonalizationRepo
from ..services.patterns.contract import LoopFamily, TrendState
from ..services.patterns.practice_service import (
    CompleteInput,
    PracticeError,
    PracticeService,
    RecommendInput,
)
from ..services.patterns.snapshot_service import PatternSnapshotService
from ..services.telemetry.reflection_events import (
    EVENT_PRACTICE_COMPLETE,
    EVENT_PRACTICE_HELPFUL,
    EVENT_PRACTICE_NOT_HELPFUL,
    TelemetryEmitter,
    get_default_emitter,
    hash_user_id,
)
from .erasure_gate import reject_erased_account

logger = logging.getLogger(__name__)

# A deleted account's token still verifies for up to an hour; refuse it
# before any handler reads or writes its data (handoff §14).
router = APIRouter(
    tags=["Reflection Room rr-1.1 practice"],
    dependencies=[Depends(reject_erased_account)],
)

Clock = Callable[[], datetime]
# Handoff D5: the practice is offered on Mirror Moment only (app types.ts).
SourceScreen = Literal["mirror_moment"]
_Id = Field(min_length=1, max_length=MAX_CLIENT_KEY_LEN)
# Stripped before the length check, so a whitespace-only id is rejected (422).
_EventId = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=MAX_CLIENT_KEY_LEN
    ),
]
# An oversized path id would make DynamoDB reject the key (500); 422 instead.
_CompletionIdPath = Path(min_length=1, max_length=MAX_CLIENT_KEY_LEN)


# ── wire models (mirrored by the app's v11/types.ts) ─────────────────────────


class RecommendPracticeRequest(BaseModel):
    snapshot_id: str = _Id
    loop_family: LoopFamily
    trend_state: Optional[TrendState]  # required key; null = Building history
    source_screen: SourceScreen


class PracticeOut(BaseModel):
    id: str
    title: str
    type: str
    duration_sec: int
    steps: list[str]


class RecommendPracticeResponse(BaseModel):
    recommendation_id: str
    snapshot_id: str
    loop_family: LoopFamily
    trend_state: Optional[TrendState]
    config_version: str
    practice: PracticeOut


class CompletePracticeRequest(BaseModel):
    completion_event_id: _EventId
    recommendation_id: str = _Id
    snapshot_id: str = _Id
    practice_id: str = _Id
    source_screen: SourceScreen
    helpful: Optional[bool] = None


class CompletePracticeResponse(BaseModel):
    completion_id: str
    completed_at: str


class FeedbackRequest(BaseModel):
    helpful: Optional[bool]  # required key; null clears the vote


class FeedbackResponse(BaseModel):
    completion_id: str
    helpful: Optional[bool]
    completed_at: str


class LegacyHelpfulRequest(BaseModel):
    helpful: bool


# ── dependencies ──────────────────────────────────────────────────────────────


def get_practice_service() -> PracticeService:
    snapshots = PatternSnapshotService(
        PatternObservationRepo(), snapshots=PatternSnapshotRepo()
    )
    return PracticeService(
        PracticeRecordRepo(), snapshots=snapshots, prefs=UserPersonalizationRepo()
    )


def get_legacy_completion_repo() -> PracticeCompletionRepo:
    return PracticeCompletionRepo()


def get_telemetry_emitter() -> TelemetryEmitter:
    return get_default_emitter()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def get_clock() -> Clock:
    return _utc_now


# ── helpers ───────────────────────────────────────────────────────────────────


def _user_id(current_user: Dict[str, Any]) -> str:
    user_id = current_user.get("id") or current_user.get("sub")
    if not user_id:
        raise HTTPException(status_code=401, detail="missing user id in claims")
    return str(user_id)


def _error(
    code: str,
    status_code: int,
    message: str,
    next_eligible_at: Optional[datetime] = None,
    now: Optional[datetime] = None,
) -> JSONResponse:
    body: Dict[str, Any] = {"error": code, "message": message}
    headers: Dict[str, str] = {}
    if next_eligible_at is not None:
        body["next_eligible_at"] = to_iso(next_eligible_at)
        elapsed_from = now or _utc_now()
        wait = max(int((next_eligible_at - elapsed_from).total_seconds()), 0)
        headers["Retry-After"] = str(wait)
    return JSONResponse(status_code=status_code, content=body, headers=headers)


def _from_practice_error(exc: PracticeError, now: datetime) -> JSONResponse:
    return _error(exc.code, exc.status_code, exc.message, exc.next_eligible_at, now)


def _idempotency_key(raw: Optional[str]) -> Optional[str]:
    key = (raw or "").strip()
    return key or None


def _recommendation_body(rec: Recommendation) -> Dict[str, Any]:
    return RecommendPracticeResponse(
        recommendation_id=rec.recommendation_id,
        snapshot_id=rec.snapshot_id,
        loop_family=rec.loop_family,  # type: ignore[arg-type]
        trend_state=rec.trend_state,  # type: ignore[arg-type]
        config_version=rec.config_version,
        practice=PracticeOut(**rec.practice.to_dict()),
    ).model_dump()


def _emit_vote(
    telemetry: TelemetryEmitter, user_id: str, completion: Completion
) -> None:
    if completion.helpful is None:
        return
    telemetry.emit(
        EVENT_PRACTICE_HELPFUL if completion.helpful else EVENT_PRACTICE_NOT_HELPFUL,
        user_hash=hash_user_id(user_id),
        practice_id=completion.practice_id,
        loop_family=completion.loop_family,
    )


# ── POST /echo/recommend-practice ─────────────────────────────────────────────


@router.post(
    "/echo/recommend-practice",
    response_model=None,
    summary="Recommend one practice for the selected family (rr-1.1)",
    description=(
        "Handoff V1.1 §11, §13. Requires an Idempotency-Key header. 409 "
        "stale_snapshot when snapshot_id is not the user's current snapshot; "
        "409 no_eligible_practice when the user's safety settings leave no "
        "practice in the family's pool. There is no cooldown: practices are "
        "repeatable. A replay with the same key returns the original "
        "recommendation."
    ),
)
async def recommend_practice(
    request: RecommendPracticeRequest,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    current_user: Dict[str, Any] = Depends(get_current_user),
    service: PracticeService = Depends(get_practice_service),
    clock: Clock = Depends(get_clock),
) -> Any:
    user_id = _user_id(current_user)
    key = _idempotency_key(idempotency_key)
    if key is None:
        return _error("idempotency_key_required", 400, "Idempotency-Key is required")
    if len(key) > MAX_CLIENT_KEY_LEN:
        return _error("invalid_idempotency_key", 400, "Idempotency-Key is too long")

    req = RecommendInput(
        snapshot_id=request.snapshot_id,
        loop_family=request.loop_family,
        trend_state=request.trend_state,
        source_screen=request.source_screen,
    )
    now = clock()
    try:
        rec = await service.recommend(user_id, req, key, now)
    except PracticeError as exc:
        logger.info("rr-1.1 recommend unavailable code=%s", exc.code)
        return _from_practice_error(exc, now)
    return _recommendation_body(rec)


# ── POST /practice/complete ───────────────────────────────────────────────────


@router.post(
    "/practice/complete",
    response_model=None,
    summary="Record a practice completion once (rr-1.1)",
    description=(
        "Handoff V1.1 §13. Idempotent on completion_event_id (the "
        "Idempotency-Key header, when sent, must equal it). A duplicate "
        "returns the original completion. Never changes loop scores."
    ),
)
async def complete_practice(
    request: CompletePracticeRequest,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    current_user: Dict[str, Any] = Depends(get_current_user),
    service: PracticeService = Depends(get_practice_service),
    telemetry: TelemetryEmitter = Depends(get_telemetry_emitter),
    clock: Clock = Depends(get_clock),
) -> Any:
    user_id = _user_id(current_user)
    event_id = request.completion_event_id  # already stripped
    header_key = _idempotency_key(idempotency_key)
    if header_key is not None and header_key != event_id:
        return _error(
            "idempotency_key_mismatch",
            400,
            "Idempotency-Key must equal completion_event_id",
        )

    req = CompleteInput(
        completion_event_id=event_id,
        recommendation_id=request.recommendation_id,
        snapshot_id=request.snapshot_id,
        practice_id=request.practice_id,
        source_screen=request.source_screen,
        helpful=request.helpful,
    )
    now = clock()
    try:
        result = await service.complete(user_id, req, now)
    except PracticeError as exc:
        return _from_practice_error(exc, now)

    completion = result.completion
    if result.created:  # a replay emits nothing new
        telemetry.emit(
            EVENT_PRACTICE_COMPLETE,
            user_hash=hash_user_id(user_id),
            practice_id=completion.practice_id,
            loop_family=completion.loop_family,
        )
        _emit_vote(telemetry, user_id, completion)
    return CompletePracticeResponse(
        completion_id=completion.completion_id,
        completed_at=to_iso(completion.completed_at),
    ).model_dump()


# ── PATCH /practice/completions/{completion_id}/feedback ──────────────────────


async def _apply_feedback(
    user_id: str,
    completion_id: str,
    helpful: Optional[bool],
    service: PracticeService,
    telemetry: TelemetryEmitter,
    now: datetime,
) -> Optional[Completion]:
    updated = await service.set_feedback(user_id, completion_id, helpful, now)
    if updated is not None:
        _emit_vote(telemetry, user_id, updated)
    return updated


@router.patch(
    "/practice/completions/{completion_id}/feedback",
    response_model=None,
    summary="Set or clear the helpful vote on an owned completion (rr-1.1)",
    description=(
        "Handoff V1.1 §13. helpful true|false|null replaces the previous vote "
        "for ranking. Does not create a completion or change completed_at."
    ),
)
async def set_feedback(
    request: FeedbackRequest,
    completion_id: str = _CompletionIdPath,
    current_user: Dict[str, Any] = Depends(get_current_user),
    service: PracticeService = Depends(get_practice_service),
    telemetry: TelemetryEmitter = Depends(get_telemetry_emitter),
    clock: Clock = Depends(get_clock),
) -> Any:
    user_id = _user_id(current_user)
    updated = await _apply_feedback(
        user_id, completion_id, request.helpful, service, telemetry, clock()
    )
    if updated is None:
        return _error("completion_not_found", 404, "Completion not found")
    return FeedbackResponse(
        completion_id=updated.completion_id,
        helpful=updated.helpful,
        completed_at=to_iso(updated.completed_at),
    ).model_dump()


# ── PATCH /practice/complete/{completion_id}/helpful (legacy alias) ───────────


@router.patch(
    "/practice/complete/{completion_id}/helpful",
    response_model=Dict[str, Any],
    summary="Legacy alias of the feedback route",
    description=(
        "Kept until every app build uses PATCH /practice/completions/{id}/"
        "feedback. rr-1.1 completions are updated through the same path; a V1 "
        "completion id ('<ts>#<uuid>', URL-encoded) updates the V1 row."
    ),
)
async def update_helpful_alias(
    request: LegacyHelpfulRequest,
    completion_id: str = _CompletionIdPath,
    current_user: Dict[str, Any] = Depends(get_current_user),
    service: PracticeService = Depends(get_practice_service),
    legacy: PracticeCompletionRepo = Depends(get_legacy_completion_repo),
    telemetry: TelemetryEmitter = Depends(get_telemetry_emitter),
    clock: Clock = Depends(get_clock),
) -> Any:
    user_id = _user_id(current_user)
    updated = await _apply_feedback(
        user_id, completion_id, request.helpful, service, telemetry, clock()
    )
    found = updated is not None
    if not found:
        found = (
            await legacy.update_helpful(
                user_id=user_id, completion_id=completion_id, helpful=request.helpful
            )
            is not None
        )
    if not found:
        return _error("completion_not_found", 404, "Completion not found")
    return {
        "success": True,
        "data": {"completion_id": completion_id},
        "message": "Helpfulness updated",
    }
