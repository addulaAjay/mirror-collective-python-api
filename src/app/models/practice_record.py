"""rr-1.1 recommendation and completion records (handoff §13).

Stored in ``mc_practice_records`` (PK ``user_id``, SK ``sk``):

  rec#<recommendation_id>   one recommendation; TTL'd
  cmp#<completion_id>       one accepted completion; the idempotency guard and
                            source of truth (vote updates land here first)
  cmt#<completed_at>#<completion_id>
                            time-ordered copy of the same completion, so the
                            cooldown/ranking read is a bounded range query

Both ids are derived from the user and the client's idempotency key, so a
retry maps to the same row and a conditional put records it exactly once.
No user-authored text is stored: only ids, families, versions and votes.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

REC_PREFIX = "rec#"
CMP_PREFIX = "cmp#"
CMT_PREFIX = "cmt#"
_ID_HEX = 24


def _derive(prefix: str, user_id: str, key: str) -> str:
    digest = hashlib.sha256(f"{user_id}\n{key}".encode("utf-8")).hexdigest()
    return prefix + digest[:_ID_HEX]


def recommendation_id_for(user_id: str, idempotency_key: str) -> str:
    return _derive("rec_", user_id, idempotency_key)


def completion_id_for(user_id: str, completion_event_id: str) -> str:
    return _derive("cmp_", user_id, completion_event_id)


def to_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def sortable_ts(dt: datetime) -> str:
    """Fixed-width UTC timestamp whose string order is time order (always
    microseconds, unlike ``isoformat``, which drops a zero fraction)."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def from_iso(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class PracticePayload:
    """The exact practice shown, frozen into the recommendation so its steps
    are never silently replaced before completion (§13)."""

    id: str
    title: str
    type: str
    duration_sec: int
    steps: Tuple[str, ...]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "type": self.type,
            "duration_sec": self.duration_sec,
            "steps": list(self.steps),
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "PracticePayload":
        return cls(
            id=str(d["id"]),
            title=str(d["title"]),
            type=str(d["type"]),
            duration_sec=int(d["duration_sec"]),
            steps=tuple(str(s) for s in d["steps"]),
        )


@dataclass(frozen=True)
class Recommendation:
    user_id: str
    recommendation_id: str
    snapshot_id: str
    loop_family: str
    trend_state: Optional[str]
    source_screen: str
    pool: str
    config_version: str
    practice: PracticePayload
    created_at: datetime

    def request_matches(
        self,
        snapshot_id: str,
        loop_family: str,
        trend_state: Optional[str],
        source_screen: str,
    ) -> bool:
        return (
            self.snapshot_id,
            self.loop_family,
            self.trend_state,
            self.source_screen,
        ) == (
            snapshot_id,
            loop_family,
            trend_state,
            source_screen,
        )

    def to_item(self, ttl: int) -> Dict[str, Any]:
        item: Dict[str, Any] = {
            "user_id": self.user_id,
            "sk": REC_PREFIX + self.recommendation_id,
            "recommendation_id": self.recommendation_id,
            "snapshot_id": self.snapshot_id,
            "loop_family": self.loop_family,
            "source_screen": self.source_screen,
            "pool": self.pool,
            "config_version": self.config_version,
            "practice_id": self.practice.id,
            "practice": json.dumps(self.practice.to_dict(), ensure_ascii=False),
            "created_at": to_iso(self.created_at),
            "ttl": ttl,
        }
        if self.trend_state is not None:
            item["trend_state"] = self.trend_state
        return item

    @classmethod
    def from_item(cls, item: Dict[str, Any]) -> "Recommendation":
        return cls(
            user_id=str(item["user_id"]),
            recommendation_id=str(item["recommendation_id"]),
            snapshot_id=str(item["snapshot_id"]),
            loop_family=str(item["loop_family"]),
            trend_state=item.get("trend_state"),
            source_screen=str(item["source_screen"]),
            pool=str(item["pool"]),
            config_version=str(item["config_version"]),
            practice=PracticePayload.from_dict(json.loads(item["practice"])),
            created_at=from_iso(str(item["created_at"])),
        )


@dataclass(frozen=True)
class Completion:
    user_id: str
    completion_id: str
    completion_event_id: str
    recommendation_id: str
    snapshot_id: str
    practice_id: str
    loop_family: str
    trend_state: Optional[str]
    source_screen: str
    config_version: str
    helpful: Optional[bool]
    completed_at: datetime
    feedback_at: Optional[datetime] = None

    def request_matches(
        self,
        recommendation_id: str,
        snapshot_id: str,
        practice_id: str,
        source_screen: str,
    ) -> bool:
        mine = (self.recommendation_id, self.snapshot_id, self.practice_id)
        return mine + (self.source_screen,) == (
            recommendation_id,
            snapshot_id,
            practice_id,
            source_screen,
        )

    def to_item(self) -> Dict[str, Any]:
        item: Dict[str, Any] = {
            "user_id": self.user_id,
            "sk": CMP_PREFIX + self.completion_id,
            "completion_id": self.completion_id,
            "completion_event_id": self.completion_event_id,
            "recommendation_id": self.recommendation_id,
            "snapshot_id": self.snapshot_id,
            "practice_id": self.practice_id,
            "loop_family": self.loop_family,
            "source_screen": self.source_screen,
            "config_version": self.config_version,
            "completed_at": to_iso(self.completed_at),
        }
        if self.trend_state is not None:
            item["trend_state"] = self.trend_state
        if self.helpful is not None:
            item["helpful"] = self.helpful
        if self.feedback_at is not None:
            item["feedback_at"] = to_iso(self.feedback_at)
        return item

    def to_index_item(self) -> Dict[str, Any]:
        """The ``cmt#`` time-ordered copy (same attributes, other key)."""
        item = self.to_item()
        item["sk"] = (
            CMT_PREFIX + sortable_ts(self.completed_at) + "#" + self.completion_id
        )
        return item

    @classmethod
    def from_item(cls, item: Dict[str, Any]) -> "Completion":
        helpful = item.get("helpful")
        feedback_at = item.get("feedback_at")
        return cls(
            user_id=str(item["user_id"]),
            completion_id=str(item["completion_id"]),
            completion_event_id=str(item["completion_event_id"]),
            recommendation_id=str(item["recommendation_id"]),
            snapshot_id=str(item["snapshot_id"]),
            practice_id=str(item["practice_id"]),
            loop_family=str(item["loop_family"]),
            trend_state=item.get("trend_state"),
            source_screen=str(item["source_screen"]),
            config_version=str(item["config_version"]),
            helpful=None if helpful is None else bool(helpful),
            completed_at=from_iso(str(item["completed_at"])),
            feedback_at=from_iso(str(feedback_at)) if feedback_at else None,
        )
