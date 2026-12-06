"""Best-effort enqueue of a saved chat turn for pattern extraction.

Called by the chat route after the user's message is persisted. It never
raises and is bounded by ``timeout`` so a slow or failing queue cannot fail or
noticeably delay the chat reply. Logs carry identifiers only.

Before sending, it writes the source's ``pending`` marker so GET
/echo/snapshot can report ``analysis_status: pending`` until the consumer
replaces it (handoff §7, §14). The marker goes first so a fast consumer's
result is never overwritten by it (and ``mark_pending`` never overwrites an
existing marker anyway). A failed marker write does not stop the send; a
send that fails after the marker leaves it pending, which times out to
``error`` and is recovered by the app's Retry (capture/recovery.py).
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any, Awaitable, Callable, Optional, Protocol

from ....core.feature_flags import reflection_room_enabled_for
from ....core.resource_names import resource_name
from ....models.pattern_observation import SourceRecord
from ....repositories.pattern_observation_repo import PatternObservationRepo
from .message import CaptureMessage, InvalidCaptureMessage
from .mode import CaptureGate, CaptureModeReader

logger = logging.getLogger(__name__)

QUEUE_KEY = "SQS_PATTERN_CAPTURE_QUEUE"
QUEUE_LOCAL_DEFAULT = "mc-pattern-capture-development"
ENQUEUE_TIMEOUT_SECONDS = 1.5

Send = Callable[[str], Awaitable[None]]


class PendingMarkers(Protocol):
    async def mark_pending(self, record: SourceRecord) -> bool: ...


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def pending_marker(msg: CaptureMessage, marked_at: datetime) -> SourceRecord:
    return SourceRecord.pending(
        user_id=msg.user_id,
        source_id=msg.source_id,
        source_version=msg.source_version,
        source_type=msg.source_type,
        observed_at=msg.observed_at,
        marked_at=marked_at,
        conversation_id=msg.conversation_id,
        message_ts=msg.message_ts,
    )


class SqsSender:
    """Sends a body to the capture queue; resolves the queue URL once."""

    def __init__(self, queue_name: Optional[str] = None):
        self._queue_name = queue_name or resource_name(QUEUE_KEY, QUEUE_LOCAL_DEFAULT)
        self._client: Any = None
        self._queue_url: Optional[str] = None

    def _sqs(self) -> Any:
        if self._client is None:
            import boto3
            from botocore.config import Config

            self._client = boto3.client(
                "sqs",
                region_name=os.getenv("AWS_REGION", "us-east-1"),
                config=Config(
                    connect_timeout=1,
                    read_timeout=1,
                    retries={"max_attempts": 2, "mode": "standard"},
                ),
            )
        return self._client

    def _send_sync(self, body: str) -> None:
        client = self._sqs()
        if self._queue_url is None:
            self._queue_url = client.get_queue_url(QueueName=self._queue_name)[
                "QueueUrl"
            ]
        client.send_message(QueueUrl=self._queue_url, MessageBody=body)

    async def __call__(self, body: str) -> None:
        await asyncio.to_thread(self._send_sync, body)


class CaptureEnqueuer:
    def __init__(
        self,
        *,
        mode_reader: CaptureModeReader,
        send: Send,
        is_tester: Callable[[str], bool] = reflection_room_enabled_for,
        timeout: float = ENQUEUE_TIMEOUT_SECONDS,
        markers: Optional[PendingMarkers] = None,
        now: Callable[[], datetime] = _utc_now,
    ):
        self._gate = CaptureGate(mode_reader, is_tester)
        self._send = send
        self._timeout = timeout
        self._markers = markers
        self._now = now

    @property
    def gate(self) -> CaptureGate:
        return self._gate

    @property
    def send(self) -> Send:
        return self._send

    async def enqueue_chat_turn(
        self,
        *,
        user_id: str,
        conversation_id: str,
        message_id: str,
        message_ts: str,
    ) -> bool:
        """True when the message was handed to SQS. Never raises."""
        started = time.monotonic()
        try:
            return await asyncio.wait_for(
                self._enqueue(
                    user_id, conversation_id, message_id, message_ts, started
                ),
                timeout=self._timeout,
            )
        except Exception as exc:  # noqa: BLE001 — capture must not break chat
            logger.warning(
                "pattern capture enqueue failed: source=%s conversation=%s "
                "error_type=%s elapsed_ms=%d",
                message_id,
                conversation_id,
                type(exc).__name__,
                _elapsed_ms(started),
            )
            return False

    async def _enqueue(
        self,
        user_id: str,
        conversation_id: str,
        message_id: str,
        message_ts: str,
        started: float,
    ) -> bool:
        if not await self._gate.allows(user_id):
            return False
        try:
            msg = CaptureMessage.for_chat_turn(
                user_id=user_id,
                conversation_id=conversation_id,
                message_id=message_id,
                message_ts=message_ts,
            )
        except InvalidCaptureMessage as exc:
            logger.error("pattern capture: unqueueable source=%s (%s)", message_id, exc)
            return False
        await self._mark_pending(msg)
        await self._send(msg.to_body())
        # elapsed_ms is added to the chat reply's latency; watch it on rollout.
        logger.info(
            "pattern capture enqueued: source=%s v%d elapsed_ms=%d",
            msg.source_id,
            msg.source_version,
            _elapsed_ms(started),
        )
        return True

    async def _mark_pending(self, msg: CaptureMessage) -> None:
        if self._markers is None:
            return
        try:
            await self._markers.mark_pending(pending_marker(msg, self._now()))
        except Exception as exc:  # noqa: BLE001 — status is secondary to capture
            logger.warning(
                "pattern capture pending marker failed: source=%s error_type=%s",
                msg.source_id,
                type(exc).__name__,
            )


def _elapsed_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


@lru_cache(maxsize=1)
def get_capture_enqueuer() -> CaptureEnqueuer:
    """Process-wide enqueuer, so the mode cache and queue URL persist."""
    return CaptureEnqueuer(
        mode_reader=CaptureModeReader(),
        send=SqsSender(),
        markers=PatternObservationRepo(),
    )
