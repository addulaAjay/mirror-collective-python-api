"""Recover a failed or stuck analysis when the app asks again (handoff §14).

The app's Retry re-reads GET /echo/snapshot. When that read reports
``analysis_status: error`` (the newest source failed extraction, or stayed
``pending`` past ``analysis_pending_timeout_minutes``), the route calls
``AnalysisRecovery.apply``, which re-enqueues that one source and reports
``pending`` so the app polls for the result. No app change and no new
endpoint: the read the app already makes is the Retry.

Bounded and safe:
  * only while capture is on for the user (``unknown`` / ``off`` -> no retry);
  * at most once per user per ``analysis_retry_min_interval_seconds``
    (a ``~requeue`` row claimed with a conditional write, shared by every
    API container);
  * at most ``analysis_retry_max_per_source`` times per source (each retry
    costs one model call);
  * idempotent: the marker flip is conditional on the marker being unchanged
    since it was read, so concurrent Retries enqueue once, and the consumer
    replays an already-processed source without a model call;
  * a send failure puts the marker back to ``error`` (attempt counted);
  * never raises and is time-bounded: the snapshot read must not fail or
    stall because of it. Logs carry source ids and error types only.

It runs on every GET /echo/snapshot that sees ``error`` (the app's Retry, its
pending poll, or just opening the room), not only on a Retry tap; the guards
above are the bound. ``RETRY_ENQUEUED_EVENT`` / ``RETRY_EXHAUSTED_EVENT`` lines
feed CloudWatch metrics (serverless.yml) so the real retry rate is visible.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Optional

from ....models.pattern_observation import SourceRecord
from ....repositories.pattern_observation_repo import PatternObservationRepo
from ..config import ScoringConfig
from ..contract import SnapshotV11
from ..snapshot_service import effective_status, evidence_lookback, latest_source
from .enqueue import Send
from .message import CaptureMessage, InvalidCaptureMessage
from .mode import CaptureGate

logger = logging.getLogger(__name__)

RECOVERY_TIMEOUT_SECONDS = 1.5
# Log tokens matched by the metric filters in serverless.yml. Keep in sync.
RETRY_ENQUEUED_EVENT = "analysis_retry_enqueued"
RETRY_EXHAUSTED_EVENT = "analysis_retry_exhausted"


class AnalysisRecovery:
    def __init__(
        self,
        *,
        repo: PatternObservationRepo,
        gate: CaptureGate,
        send: Send,
        cfg: ScoringConfig,
        timeout: float = RECOVERY_TIMEOUT_SECONDS,
    ):
        self._repo = repo
        self._gate = gate
        self._send = send
        self._cfg = cfg
        self._timeout = timeout

    async def apply(
        self, user_id: str, snapshot: SnapshotV11, now: datetime
    ) -> SnapshotV11:
        """``snapshot`` as ``pending`` if a retry was enqueued, else as is."""
        if snapshot.analysis_status != "error":
            return snapshot
        try:
            requeued = await asyncio.wait_for(
                self._retry(user_id, now), timeout=self._timeout
            )
        except Exception as exc:  # noqa: BLE001 — never fail the snapshot read
            logger.warning(
                "pattern analysis retry failed: error_type=%s", type(exc).__name__
            )
            return snapshot
        if not requeued:
            return snapshot
        return snapshot.model_copy(update={"analysis_status": "pending"})

    async def _retry(self, user_id: str, now: datetime) -> bool:
        if await self._gate.decide(user_id) != "allow":
            return False
        window = await self._repo.load_window(
            user_id, now - evidence_lookback(self._cfg)
        )
        source = latest_source(window.sources, now)
        if source is None or not self._retryable(source, now):
            return False
        msg = self._message(source)
        if msg is None:
            return False
        interval = timedelta(seconds=self._cfg.analysis_retry_min_interval_seconds)
        if not await self._repo.claim_requeue_slot(user_id, now, interval):
            logger.info("pattern analysis retry rate-limited: source=%s", msg.source_id)
            return False
        flipped = await self._repo.requeue(source, now)
        if flipped is None:
            return False  # a concurrent Retry already took it
        try:
            await self._send(msg.to_body())
        except Exception:
            await self._repo.restore(source, flipped)
            raise
        logger.info(
            "%s: pattern analysis retry enqueued: source=%s v%d retry=%d",
            RETRY_ENQUEUED_EVENT,
            msg.source_id,
            msg.source_version,
            flipped.retry_count,
        )
        return True

    def _retryable(self, source: SourceRecord, now: datetime) -> bool:
        timeout = timedelta(minutes=self._cfg.analysis_pending_timeout_minutes)
        if effective_status(source, now, timeout) != "error":
            return False
        if source.retry_count >= self._cfg.analysis_retry_max_per_source:
            logger.info(
                "%s: pattern analysis retry cap reached: source=%s retries=%d",
                RETRY_EXHAUSTED_EVENT,
                source.source_id,
                source.retry_count,
            )
            return False
        return True

    @staticmethod
    def _message(source: SourceRecord) -> Optional[CaptureMessage]:
        if source.source_type != "chat" or not (
            source.conversation_id and source.message_ts
        ):
            return None
        try:
            return CaptureMessage.for_chat_turn(
                user_id=source.user_id,
                conversation_id=source.conversation_id,
                message_id=source.source_id,
                message_ts=source.message_ts,
                source_version=source.source_version,
            )
        except InvalidCaptureMessage:
            logger.error(
                "pattern analysis retry: unqueueable source=%s", source.source_id
            )
            return None
