"""SQS consumer for the rr-1.1 capture pipeline (handoff §2 stages 1-2).

Triggered by the pattern-capture queue (serverless.yml ``patternCapture``).
Each record is one saved chat turn, identified only by ids; the processor
re-reads it, runs the extractor and stores observations idempotently.

Returns a partial-batch response so only records that did not complete are
retried. After ``maxReceiveCount`` attempts SQS moves a record to the DLQ,
which is alarmed. See docs/reflection-room-v1_1/CAPTURE_PIPELINE.md.
"""

from __future__ import annotations

import asyncio
import logging
import traceback
from functools import lru_cache
from typing import Any, Dict, List, Optional

from ..repositories.pattern_observation_repo import PatternObservationRepo
from ..services.openai_service import get_openai_service
from ..services.patterns.capture.message import CaptureMessage, InvalidCaptureMessage
from ..services.patterns.capture.mode import CaptureGate, CaptureModeReader
from ..services.patterns.capture.processor import (
    CaptureProcessor,
    CaptureRetryableError,
)
from ..services.patterns.capture.source_reader import ChatSourceReader
from ..services.patterns.extractor import PatternExtractor

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

# Records in one batch processed at once. Matches the event's batchSize, so a
# full batch costs one extraction's latency, not five.
MAX_PARALLEL_RECORDS = 5

# One loop per container. The cached OpenAI client's connection pool is bound
# to the loop it first ran on, so asyncio.run() per invocation would break
# warm invocations.
_loop: Optional[asyncio.AbstractEventLoop] = None


@lru_cache(maxsize=1)
def get_processor() -> CaptureProcessor:
    return CaptureProcessor(
        reader=ChatSourceReader(),
        repo=PatternObservationRepo(),
        extractor=PatternExtractor(get_openai_service()),
        # Same switch as the enqueuer: turning capture off stops the backlog.
        gate=CaptureGate(CaptureModeReader()),
    )


def _where(exc: BaseException) -> str:
    frames = traceback.extract_tb(exc.__traceback__)
    if not frames:
        return "?"
    last = frames[-1]
    return f"{last.filename.rsplit('/', 1)[-1]}:{last.lineno}"


async def _handle_record(
    record: Dict[str, Any], processor: Any, gate: asyncio.Semaphore
) -> bool:
    """True when the record completed and can be deleted from the queue."""
    message_id = record.get("messageId", "?")
    try:
        msg = CaptureMessage.from_body(record.get("body", ""))
    except InvalidCaptureMessage as exc:
        # A malformed body can never succeed: acknowledge it instead of
        # cycling it through retries into the DLQ.
        logger.error("pattern capture poison message dropped %s: %s", message_id, exc)
        return True
    async with gate:
        try:
            await processor.process(msg)
            return True
        except CaptureRetryableError as exc:
            logger.warning("pattern capture will retry %s: %s", message_id, exc)
        except Exception as exc:  # noqa: BLE001 — report, let SQS retry/DLQ
            # Type and failing line only: exception messages (e.g. pydantic
            # errors) can echo input values, and chat text must not be logged.
            logger.error(
                "pattern capture failed %s source=%s error_type=%s at=%s",
                message_id,
                msg.source_id,
                type(exc).__name__,
                _where(exc),
            )
    return False


async def handle_records(
    records: List[Dict[str, Any]], processor: Any
) -> Dict[str, List[Dict[str, str]]]:
    gate = asyncio.Semaphore(MAX_PARALLEL_RECORDS)
    done = await asyncio.gather(*(_handle_record(r, processor, gate) for r in records))
    failures = [
        {"itemIdentifier": r.get("messageId", "")}
        for r, ok in zip(records, done)
        if not ok
    ]
    logger.info(
        "pattern capture batch: records=%d failed=%d", len(records), len(failures)
    )
    return {"batchItemFailures": failures}


def _event_loop() -> asyncio.AbstractEventLoop:
    global _loop
    if _loop is None or _loop.is_closed():
        _loop = asyncio.new_event_loop()
    return _loop


def lambda_handler(event: Dict[str, Any], context: Any) -> Dict[str, Any]:
    records = (event or {}).get("Records") or []
    return _event_loop().run_until_complete(handle_records(records, get_processor()))
