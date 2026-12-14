"""Mirror Pledge V2 routes, contract pledge-1.1.

Routes (mounted at ``/api``):
  GET  /pledge/state                     phase, cycle, my vote, eligibility, ledger
                                         (latest + per-quarter history)
  POST /pledge/cycles/{cycle_id}/votes   cast one vote per cycle

Bodies are bare JSON, like the rr-1.1 practice routes. Typed failures are
``{"error": code, "message": str, ...}``:

  403 feature_disabled   rollout flag off for this caller (checked first)
  404 cycle_not_found    unknown cycle, or a test cycle and not a tester
  409 voting_not_open / voting_closed     server clock vs the vote window
  422 invalid_cause      missing cause_id, or not one of the cycle's candidates
  403 not_eligible       not an active paid member (trials are not eligible)
  409 already_voted      a different cause is stored (+ ``my_vote``)

A vote is 201 ``{"vote", "created": true}``; the same cause again is 200 with
``created: false`` (safe retry). The vote row itself is the idempotency
record, so there is no @idempotent decorator; an Idempotency-Key header is
accepted and only logged.

Every route sits behind ``reject_erased_account`` (401 for a deleted account
whose token is still valid). With PROD_MIRROR_PLEDGE_ENABLED unset the flag is
off in production and every route answers 403 except to allowlisted testers.

Fixtures shared with the app: contracts/pledge-1.1/fixtures (pledge-1.0 kept
frozen for older app builds).
"""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Optional

from fastapi import APIRouter, Body, Depends, Header, HTTPException
from fastapi.responses import JSONResponse

from ..core import feature_flags
from ..core.entitlements import is_paid_member
from ..core.security import get_current_user
from ..repositories.pledge_cycle_repo import PledgeCycleRepo
from ..repositories.pledge_vote_repo import PledgeVoteRepo
from ..services.pledge.cause_catalog import load_cause_catalog
from ..services.pledge.pledge_service import PledgeError, PledgeService, vote_body
from .erasure_gate import reject_erased_account

logger = logging.getLogger(__name__)

router = APIRouter(
    tags=["Mirror Pledge"],
    dependencies=[Depends(reject_erased_account)],
)

Clock = Callable[[], datetime]


# ── dependencies ──────────────────────────────────────────────────────────────


def get_pledge_service() -> PledgeService:
    return PledgeService(
        cycles=PledgeCycleRepo(),
        votes=PledgeVoteRepo(),
        catalog=load_cause_catalog(),
        is_eligible=is_paid_member,
        is_tester=feature_flags.is_mirror_pledge_tester,
    )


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
    code: str, status_code: int, message: str, extra: Optional[Dict[str, Any]] = None
) -> JSONResponse:
    body: Dict[str, Any] = {"error": code, "message": message, **(extra or {})}
    return JSONResponse(status_code=status_code, content=body)


def _from_pledge_error(exc: PledgeError) -> JSONResponse:
    return _error(exc.code, exc.status_code, exc.message, exc.extra)


def _feature_disabled(user_id: str) -> Optional[JSONResponse]:
    # Read through the module so a cold start's env (and tests) decide.
    if feature_flags.mirror_pledge_enabled_for(user_id):
        return None
    return _error("feature_disabled", 403, "Mirror Pledge is not available yet")


def _key_fingerprint(raw: Optional[str]) -> Optional[str]:
    key = (raw or "").strip()
    if not key:
        return None
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]


# ── GET /pledge/state ─────────────────────────────────────────────────────────


@router.get(
    "/pledge/state",
    response_model=None,
    summary="Mirror Pledge state for the caller (pledge-1.1)",
    description=(
        "Phase derived from the latest cycle's timestamps against the server "
        "clock; the caller's vote; eligibility (active paid members only); "
        "the ledger with one entry per published quarter, newest first. Never "
        "returns tallies. 403 feature_disabled when the rollout flag is off."
    ),
)
async def get_state(
    current_user: Dict[str, Any] = Depends(get_current_user),
    service: PledgeService = Depends(get_pledge_service),
    clock: Clock = Depends(get_clock),
) -> Any:
    user_id = _user_id(current_user)
    disabled = _feature_disabled(user_id)
    if disabled is not None:
        return disabled
    return await service.state(user_id, clock())


# ── POST /pledge/cycles/{cycle_id}/votes ──────────────────────────────────────


@router.post(
    "/pledge/cycles/{cycle_id}/votes",
    response_model=None,
    status_code=201,
    summary="Cast the caller's one vote in a cycle (pledge-1.1)",
    description=(
        "Body {cause_id}. 201 created; 200 replay of the same cause; 409 "
        "already_voted (+my_vote) for a different cause; 409 voting_not_open/"
        "voting_closed; 403 not_eligible (not an active paid member); 404 "
        "cycle_not_found; 422 invalid_cause. Idempotency-Key is optional "
        "and only logged."
    ),
)
async def cast_vote(
    cycle_id: str,
    payload: Optional[Dict[str, Any]] = Body(None),
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    current_user: Dict[str, Any] = Depends(get_current_user),
    service: PledgeService = Depends(get_pledge_service),
    clock: Clock = Depends(get_clock),
) -> Any:
    user_id = _user_id(current_user)
    disabled = _feature_disabled(user_id)
    if disabled is not None:
        return disabled

    cause_id = (payload or {}).get("cause_id")
    try:
        result = await service.vote(user_id, cycle_id, cause_id, clock())
    except PledgeError as exc:
        logger.info(
            "pledge vote refused code=%s cycle=%s key=%s",
            exc.code,
            cycle_id[:64],
            _key_fingerprint(idempotency_key),
        )
        return _from_pledge_error(exc)

    logger.info(
        "pledge vote cycle=%s created=%s key=%s",
        result.vote.cycle_id,
        result.created,
        _key_fingerprint(idempotency_key),
    )
    return JSONResponse(
        status_code=201 if result.created else 200,
        content={"vote": vote_body(result.vote), "created": result.created},
    )
