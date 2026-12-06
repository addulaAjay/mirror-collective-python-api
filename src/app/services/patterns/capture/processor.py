"""Capture consumer core: one queue message -> stored observations.

Order of checks (handoff §4, §13, §14):
  0. capture off / user not allowed -> skipped (no read, no model call); the
     kill switch therefore also drains the backlog and DLQ redrives. Switch
     unreadable -> ``CaptureRetryableError`` (SQS redelivers; never skipped)
  1. erased account            -> ignored (no model call)
  2. saved turn missing/foreign -> source deleted: evidence removed, tombstone
  3. not a user turn / stale    -> skipped
  4. already accepted           -> replayed (a retry reuses the result)
  5. extract and store; an extraction error stores an error marker and raises
     ``CaptureRetryableError`` so SQS retries it, then dead-letters it.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Literal, Optional

from ....repositories.pattern_observation_repo import PatternObservationRepo
from ..extractor import ExtractionSource, PatternExtractor
from .message import CaptureMessage
from .mode import CaptureGate
from .source_reader import ChatSourceReader

logger = logging.getLogger(__name__)

Status = Literal["stored", "replayed", "deleted", "skipped", "ignored"]


class CaptureRetryableError(RuntimeError):
    """Processing failed in a way a later attempt may fix."""


@dataclass(frozen=True)
class CaptureOutcome:
    status: Status
    observations: int = 0


class CaptureProcessor:
    def __init__(
        self,
        *,
        reader: ChatSourceReader,
        repo: PatternObservationRepo,
        extractor: PatternExtractor,
        gate: Optional[CaptureGate] = None,
    ):
        self._reader = reader
        self._repo = repo
        self._extractor = extractor
        self._gate = gate

    async def process(self, msg: CaptureMessage) -> CaptureOutcome:
        outcome = await self._process(msg)
        logger.info(
            "pattern capture processed: source=%s v%d status=%s observations=%d",
            msg.source_id,
            msg.source_version,
            outcome.status,
            outcome.observations,
        )
        return outcome

    async def _process(self, msg: CaptureMessage) -> CaptureOutcome:
        if self._gate is not None:
            decision = await self._gate.decide(msg.user_id)
            if decision == "unknown":
                raise CaptureRetryableError("capture switch unreadable")
            if decision == "deny":
                return CaptureOutcome("skipped")
        if await self._repo.is_user_erased(msg.user_id):
            return CaptureOutcome("ignored")

        saved = await self._reader.load(msg)
        if saved is None:
            removed = await self._repo.delete_source(
                msg.user_id, msg.observed_at, msg.source_id
            )
            return CaptureOutcome("deleted", removed)
        if saved.role != "user" or saved.version != msg.source_version:
            return CaptureOutcome("skipped")

        existing = await self._repo.get_source(
            msg.user_id, msg.observed_at, msg.source_id, msg.source_version
        )
        if existing is not None and existing.status == "complete":
            return CaptureOutcome("replayed", existing.observation_count)

        return await self._extract_and_store(msg, saved.text)

    async def _extract_and_store(
        self, msg: CaptureMessage, text: str
    ) -> CaptureOutcome:
        source = ExtractionSource(
            user_id=msg.user_id,
            source_id=msg.source_id,
            source_version=msg.source_version,
            source_type=msg.source_type,
            observed_at=msg.observed_at,
            text=text,
            context=await self._reader.context_before(msg),
        )
        result = await self._extractor.extract(source)
        written = await self._repo.save_source_result(
            result.source, list(result.observations)
        )
        if not written:
            # Deleted, superseded or erased meanwhile: nothing left to retry.
            return CaptureOutcome("ignored")
        if not result.ok:
            raise CaptureRetryableError(
                f"extraction {result.source.error_code} for source {msg.source_id}"
            )
        return CaptureOutcome("stored", len(result.observations))
