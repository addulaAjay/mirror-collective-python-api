"""The SQS message for one saved source version (handoff §2 stage 1, §13).

Identifiers only. The consumer re-reads the saved message from the messages
table, so user text never sits in the queue, its DLQ or a redrive.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

SCHEMA_VERSION = 1


class InvalidCaptureMessage(ValueError):
    """A queue body that can never be processed (poison message)."""


def _utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_message_ts(value: str) -> datetime:
    """Messages-table timestamps are ISO-8601 with a trailing ``Z``."""
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("message timestamp must carry a timezone")
    return parsed.astimezone(timezone.utc)


class CaptureMessage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_: Literal[1] = Field(alias="schema", default=SCHEMA_VERSION)
    event: Literal["source_saved"] = "source_saved"
    user_id: str = Field(min_length=1, max_length=128)
    source_type: Literal["chat"] = "chat"
    # Becomes part of the observation sort key, which uses '#' as separator.
    source_id: str = Field(min_length=1, max_length=128, pattern=r"^[^#]+$")
    source_version: int = Field(ge=1)
    conversation_id: str = Field(min_length=1, max_length=128)
    # The messages-table sort key of the saved turn, verbatim.
    message_ts: str = Field(min_length=1, max_length=64)
    enqueued_at: str

    @field_validator("message_ts")
    @classmethod
    def _parseable(cls, v: str) -> str:
        parse_message_ts(v)
        return v

    @property
    def observed_at(self) -> datetime:
        return parse_message_ts(self.message_ts)

    @classmethod
    def for_chat_turn(
        cls,
        *,
        user_id: str,
        conversation_id: str,
        message_id: str,
        message_ts: str,
        source_version: int = 1,
    ) -> "CaptureMessage":
        try:
            return cls(
                user_id=user_id,
                source_id=message_id,
                source_version=source_version,
                conversation_id=conversation_id,
                message_ts=message_ts,
                enqueued_at=_utc_iso(datetime.now(timezone.utc)),
            )
        except ValidationError as exc:
            raise InvalidCaptureMessage(_summary(exc)) from exc

    def to_body(self) -> str:
        return json.dumps(self.model_dump(by_alias=True), separators=(",", ":"))

    @classmethod
    def from_body(cls, body: str) -> "CaptureMessage":
        try:
            data = json.loads(body)
        except (TypeError, ValueError) as exc:
            raise InvalidCaptureMessage("body is not JSON") from exc
        if not isinstance(data, dict):
            raise InvalidCaptureMessage("body is not a JSON object")
        try:
            return cls.model_validate(data)
        except ValidationError as exc:
            raise InvalidCaptureMessage(_summary(exc)) from exc


def _summary(exc: ValidationError) -> str:
    """Field names and error types only; never the offending values."""
    return ", ".join(
        f"{'.'.join(str(p) for p in e['loc'])}:{e['type']}" for e in exc.errors()
    )
