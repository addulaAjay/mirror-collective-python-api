"""Domain models for ``mc_pattern_observations`` (handoff §4, §13).

One table, PK ``user_id``, SK ``sk``. Three row kinds share a source prefix
``{observed_at}#{source_id}#`` so every row for a source is one ``begins_with``
query and the whole 14-day scoring window is one range query:

  observation  {at}#{source}#{version:06d}#{family}   one per family per version
  source       {at}#{source}#{version:06d}#~source    processing marker
  tombstone    {at}#{source}#~deleted                 source deleted; blocks late writes
  erased       ~erased                                account deleted; blocks late writes
  requeue      ~requeue                               per-user Retry rate limit

A source marker's ``status`` is ``pending`` from enqueue until the consumer
replaces it with ``complete`` or ``error`` (``processed_at`` is when the
current status was set). Markers also keep the ids needed to re-enqueue the
source (``conversation_id``, ``message_ts``) and how often it was retried.

Only spans are stored, never the user's text (it stays in the messages table).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..services.patterns.contract import LoopFamily

SourceType = Literal["chat", "reflection"]
SourceStatus = Literal["complete", "error", "pending"]

SOURCE_SUFFIX = "~source"
TOMBSTONE_SUFFIX = "~deleted"
# Sorts after every timestamp-prefixed key, so it never lands in a scoring
# window query's results as anything but a non-observation row.
ERASED_SK = "~erased"
REQUEUE_SK = "~requeue"
_TS_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"


def format_ts(dt: datetime) -> str:
    """Fixed-width UTC timestamp so sort keys order chronologically."""
    if dt.tzinfo is None:
        raise ValueError("timestamps must be timezone-aware")
    return dt.astimezone(timezone.utc).strftime(_TS_FORMAT)


def parse_ts(value: str) -> datetime:
    return datetime.strptime(value, _TS_FORMAT).replace(tzinfo=timezone.utc)


def source_prefix(observed_at: datetime, source_id: str) -> str:
    if "#" in source_id:
        raise ValueError("source_id must not contain '#'")
    return f"{format_ts(observed_at)}#{source_id}#"


def version_prefix(observed_at: datetime, source_id: str, version: int) -> str:
    return f"{source_prefix(observed_at, source_id)}{version:06d}#"


class _Record(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    user_id: str = Field(min_length=1)
    source_id: str = Field(min_length=1)
    source_version: int = Field(ge=1)
    source_type: SourceType
    observed_at: datetime

    @field_validator("observed_at")
    @classmethod
    def _aware(cls, v: datetime) -> datetime:
        if v.tzinfo is None:
            raise ValueError("observed_at must be timezone-aware")
        return v.astimezone(timezone.utc)

    def _base_item(self) -> Dict[str, Any]:
        item = self.model_dump()
        item["observed_at"] = format_ts(self.observed_at)
        return item


class ObservationRecord(_Record):
    loop_family: LoopFamily
    raw_level: int = Field(ge=0, le=4)
    confidence: float = Field(ge=0, le=1)
    evidence_start: int = Field(ge=0)
    evidence_end: int = Field(ge=0)
    pattern_tags: List[str] = Field(default_factory=list)
    rationale: str = Field(default="", max_length=500)
    extractor_version: str
    config_version: str

    @model_validator(mode="after")
    def _span(self) -> "ObservationRecord":
        if self.evidence_end <= self.evidence_start:
            raise ValueError("evidence_end must be greater than evidence_start")
        return self

    @property
    def sk(self) -> str:
        return (
            version_prefix(self.observed_at, self.source_id, self.source_version)
            + self.loop_family
        )

    def to_item(self) -> Dict[str, Any]:
        return {**self._base_item(), "sk": self.sk, "kind": "observation"}

    @classmethod
    def from_item(cls, item: Dict[str, Any]) -> "ObservationRecord":
        data = {k: v for k, v in item.items() if k not in ("sk", "kind")}
        data["observed_at"] = parse_ts(data["observed_at"])
        return cls.model_validate(data)


class SourceRecord(_Record):
    status: SourceStatus
    observation_count: int = Field(ge=0)
    extractor_version: str
    processed_at: datetime
    error_code: str = ""
    # Enough to rebuild the queue message for a Retry (chat sources).
    conversation_id: str = ""
    message_ts: str = ""
    retry_count: int = Field(default=0, ge=0)

    @classmethod
    def pending(
        cls,
        *,
        user_id: str,
        source_id: str,
        source_version: int,
        source_type: SourceType,
        observed_at: datetime,
        marked_at: datetime,
        conversation_id: str,
        message_ts: str,
    ) -> "SourceRecord":
        """Marker written when a source is queued, before it is processed."""
        return cls(
            user_id=user_id,
            source_id=source_id,
            source_version=source_version,
            source_type=source_type,
            observed_at=observed_at,
            status="pending",
            observation_count=0,
            extractor_version="",
            processed_at=marked_at,
            conversation_id=conversation_id,
            message_ts=message_ts,
        )

    @property
    def sk(self) -> str:
        return (
            version_prefix(self.observed_at, self.source_id, self.source_version)
            + SOURCE_SUFFIX
        )

    def to_item(self) -> Dict[str, Any]:
        item = {**self._base_item(), "sk": self.sk, "kind": "source"}
        item["processed_at"] = format_ts(self.processed_at)
        return item

    @classmethod
    def from_item(cls, item: Dict[str, Any]) -> "SourceRecord":
        data = {k: v for k, v in item.items() if k not in ("sk", "kind")}
        data["observed_at"] = parse_ts(data["observed_at"])
        data["processed_at"] = parse_ts(data["processed_at"])
        return cls.model_validate(data)
