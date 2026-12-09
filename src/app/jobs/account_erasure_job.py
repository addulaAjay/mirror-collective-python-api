"""SQS consumer that erases a deleted account's Reflection Room data (§14).

Triggered by the account-erasure queue (serverless.yml ``accountErasure``).
Each record is one deleted account, identified by its user id only. The
request path already wrote the ``~erased`` marker, so the data is unreadable;
this job deletes the rows (services/account_erasure.py).

Partial-batch response: a record whose erasure did not complete is retried
(every step is idempotent). After ``maxReceiveCount`` attempts SQS moves it to
the DLQ, which is alarmed. Runbook: docs/reflection-room-v1_1/ACCOUNT_ERASURE.md.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable, Dict, List, Optional

from ..services.account_erasure import (
    ERASURE_FAILED_LOG,
    ErasureIncomplete,
    ErasureMessage,
    InvalidErasureMessage,
    erase_reflection_room,
)

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

Run = Callable[[str], Awaitable[Any]]

_loop: Optional[asyncio.AbstractEventLoop] = None


async def _handle_record(record: Dict[str, Any], run: Run) -> bool:
    """True when the record is finished and can be deleted from the queue."""
    message_id = record.get("messageId", "?")
    try:
        msg = ErasureMessage.from_body(record.get("body", ""))
    except InvalidErasureMessage as exc:
        # Can never succeed: acknowledge, but alarm so the account is found.
        logger.error(
            "%s: poison message %s dropped (%s)", ERASURE_FAILED_LOG, message_id, exc
        )
        return True
    try:
        await run(msg.user_id)
        return True
    except ErasureIncomplete:
        pass  # already logged per step
    except Exception as exc:  # noqa: BLE001 — report, let SQS retry/DLQ
        logger.error(
            "%s: user_id=%s message=%s error_type=%s",
            ERASURE_FAILED_LOG,
            msg.user_id,
            message_id,
            type(exc).__name__,
        )
    return False


async def handle_records(
    records: List[Dict[str, Any]], run: Run = erase_reflection_room
) -> Dict[str, List[Dict[str, str]]]:
    failures = []
    for record in records:  # batchSize is 1; sequential keeps DDB bursts low
        if not await _handle_record(record, run):
            failures.append({"itemIdentifier": record.get("messageId", "")})
    return {"batchItemFailures": failures}


def _event_loop() -> asyncio.AbstractEventLoop:
    global _loop
    if _loop is None or _loop.is_closed():
        _loop = asyncio.new_event_loop()
    return _loop


def lambda_handler(event: Dict[str, Any], context: Any) -> Dict[str, Any]:
    records = (event or {}).get("Records") or []
    return _event_loop().run_until_complete(handle_records(records))
