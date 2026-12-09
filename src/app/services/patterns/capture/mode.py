"""Capture on/off switch, read at runtime from SSM Parameter Store.

Why not a Lambda environment variable: the environment is at its 4 KB limit
(see core/resource_names.py). The parameter is created per stage by
serverless.yml (``custom.patternCapture.mode``) and can also be flipped in the
console as a kill switch; a running container picks the change up within
``CACHE_TTL_SECONDS``.

Values: ``off`` (default) | ``testers`` (users who can see Reflection Room,
core/feature_flags.py) | ``all``. Any other value or a missing parameter is a
definite ``off``.

A read error or a slow read is ``unknown``, not ``off``, and is cached for only
``UNKNOWN_TTL_SECONDS``. The two callers treat it differently:
  * the enqueuer (chat request path) skips the enqueue: chat never fails or
    waits on capture;
  * the consumer raises a retryable error, so SQS redelivers the record once
    the switch is readable again instead of acknowledging real work as
    skipped (it reaches the alarmed DLQ if the outage outlasts the retries).

The parameter is owned by CloudFormation: a manual console/CLI edit is reset
to ``custom.patternCapture.mode`` on the next deploy that changes it. The
durable kill switch is the serverless.yml value (CAPTURE_PIPELINE.md).
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any, Awaitable, Callable, Literal, Optional, Protocol, Tuple

from ....core.feature_flags import reflection_room_enabled_for

logger = logging.getLogger(__name__)

CaptureMode = Literal["off", "testers", "all", "unknown"]
_VALID: Tuple[CaptureMode, ...] = ("off", "testers", "all")
Decision = Literal["allow", "deny", "unknown"]

PARAMETER_TEMPLATE = "/mirror-collective/{stage}/reflection-room/capture-mode"
CACHE_TTL_SECONDS = 300.0
# Short, so a transient SSM failure clears quickly, but long enough that an
# outage costs one SSM call per container per 30s rather than one per turn.
UNKNOWN_TTL_SECONDS = 30.0
READ_TIMEOUT_SECONDS = 1.0

Fetch = Callable[[str], Awaitable[Optional[str]]]


def parameter_name(stage: str) -> str:
    return PARAMETER_TEMPLATE.format(stage=stage)


def _parse(value: Any) -> CaptureMode:
    if not isinstance(value, str):
        return "off"
    cleaned = value.strip().lower()
    for mode in _VALID:
        if cleaned == mode:
            return mode
    return "off"


_ssm_client: Any = None


def _client() -> Any:
    global _ssm_client
    if _ssm_client is None:
        import boto3
        from botocore.config import Config

        _ssm_client = boto3.client(
            "ssm",
            region_name=os.getenv("AWS_REGION", "us-east-1"),
            config=Config(
                connect_timeout=1,
                read_timeout=1,
                retries={"max_attempts": 1, "mode": "standard"},
            ),
        )
    return _ssm_client


async def fetch_parameter(name: str) -> Optional[str]:
    """Read one SSM String parameter; None when it does not exist."""

    def _get() -> Optional[str]:
        client = _client()
        try:
            response = client.get_parameter(Name=name)
        except client.exceptions.ParameterNotFound:
            return None
        return response["Parameter"]["Value"]

    return await asyncio.to_thread(_get)


class CaptureModeReader:
    def __init__(
        self,
        fetch: Fetch = fetch_parameter,
        *,
        stage: Optional[str] = None,
        clock: Callable[[], float] = time.monotonic,
        ttl: float = CACHE_TTL_SECONDS,
        unknown_ttl: float = UNKNOWN_TTL_SECONDS,
        timeout: float = READ_TIMEOUT_SECONDS,
    ):
        self._fetch = fetch
        self._stage = os.getenv("STAGE", "") if stage is None else stage
        self._clock = clock
        self._ttl = ttl
        self._unknown_ttl = unknown_ttl
        self._timeout = timeout
        self._cached: Optional[Tuple[CaptureMode, float]] = None

    async def mode(self) -> CaptureMode:
        if not self._stage:
            return "off"  # local dev / tests: no stage, no SSM call
        now = self._clock()
        if self._cached:
            cached, at = self._cached
            ttl = self._unknown_ttl if cached == "unknown" else self._ttl
            if now - at < ttl:
                return cached
        mode = await self._read()
        self._cached = (mode, now)
        return mode

    async def _read(self) -> CaptureMode:
        name = parameter_name(self._stage)
        try:
            value = await asyncio.wait_for(self._fetch(name), timeout=self._timeout)
        except Exception as exc:  # noqa: BLE001 — any failure means "unknown"
            logger.warning(
                "pattern capture mode unreadable (%s); unknown for %.0fs "
                "(enqueue skipped, consumer retries)",
                type(exc).__name__,
                self._unknown_ttl,
            )
            return "unknown"
        return _parse(value)


class ModeSource(Protocol):
    async def mode(self) -> CaptureMode: ...


class CaptureGate:
    """Whether capture is on for a user right now.

    Checked by the enqueuer (before a turn is queued) and again by the
    consumer (before the model is called), so the kill switch also stops the
    backlog already in the queue or redriven from the DLQ, and a user who has
    left the tester list is no longer processed.
    """

    def __init__(
        self,
        mode_reader: ModeSource,
        is_tester: Callable[[str], bool] = reflection_room_enabled_for,
    ):
        self._mode_reader = mode_reader
        self._is_tester = is_tester

    async def decide(self, user_id: str) -> Decision:
        mode = await self._mode_reader.mode()
        if mode == "unknown":
            return "unknown"
        if mode == "all" or (mode == "testers" and self._is_tester(user_id)):
            return "allow"
        return "deny"

    async def allows(self, user_id: str) -> bool:
        """Enqueue-side check: ``unknown`` means skip (chat must not fail)."""
        return await self.decide(user_id) == "allow"
