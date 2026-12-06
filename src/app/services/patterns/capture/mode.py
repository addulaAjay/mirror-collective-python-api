"""Capture on/off switch, read at runtime from SSM Parameter Store.

Why not a Lambda environment variable: the environment is at its 4 KB limit
(see core/resource_names.py). The parameter is created per stage by
serverless.yml (``custom.patternCapture.mode``) and can also be flipped in the
console as a kill switch; a running container picks the change up within
``CACHE_TTL_SECONDS``.

Values: ``off`` (default) | ``testers`` (users who can see Reflection Room,
core/feature_flags.py) | ``all``. Anything else, a missing parameter, a read
error or a slow read means ``off``: capture is an enrichment, so it fails
closed.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any, Awaitable, Callable, Literal, Optional, Protocol, Tuple

from ....core.feature_flags import reflection_room_enabled_for

logger = logging.getLogger(__name__)

CaptureMode = Literal["off", "testers", "all"]
_VALID: Tuple[CaptureMode, ...] = ("off", "testers", "all")

PARAMETER_TEMPLATE = "/mirror-collective/{stage}/reflection-room/capture-mode"
CACHE_TTL_SECONDS = 300.0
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
        timeout: float = READ_TIMEOUT_SECONDS,
    ):
        self._fetch = fetch
        self._stage = os.getenv("STAGE", "") if stage is None else stage
        self._clock = clock
        self._ttl = ttl
        self._timeout = timeout
        self._cached: Optional[Tuple[CaptureMode, float]] = None

    async def mode(self) -> CaptureMode:
        if not self._stage:
            return "off"  # local dev / tests: no stage, no SSM call
        now = self._clock()
        if self._cached and now - self._cached[1] < self._ttl:
            return self._cached[0]
        mode = await self._read()
        self._cached = (mode, now)
        return mode

    async def _read(self) -> CaptureMode:
        name = parameter_name(self._stage)
        try:
            value = await asyncio.wait_for(self._fetch(name), timeout=self._timeout)
        except Exception as exc:  # noqa: BLE001 — any failure means "off"
            logger.warning(
                "pattern capture mode unreadable (%s); capture off for %.0fs",
                type(exc).__name__,
                self._ttl,
            )
            return "off"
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

    async def allows(self, user_id: str) -> bool:
        mode = await self._mode_reader.mode()
        if mode == "all":
            return True
        return mode == "testers" and self._is_tester(user_id)
