"""Wire contract rr-1.1 for GET /echo/snapshot (handoff §7, §14).

Mirrored in the app as TypeScript types. Field names are final; the old
``loop_id`` / ``tone_state`` / ``strength`` keys are not part of rr-1.1.
"""

from __future__ import annotations

from datetime import datetime
from typing import List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

LoopFamily = Literal[
    "pressure", "overwhelm", "grief", "self_silencing", "agency", "transition"
]
TrendState = Literal["rising", "steady", "softening"]
TrendStatus = Literal["available", "insufficient_history"]
IntensityLabel = Literal["low", "medium", "high"]
SnapshotStatus = Literal["ready", "insufficient_evidence", "stale"]
AnalysisStatus = Literal["complete", "pending", "error"]


class ScoringContext(BaseModel):
    """Restricted developer view only; never sent to normal clients."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    current_days: int
    baseline_days: int
    current_score: float
    baseline_score: Optional[float]
    trend_delta: Optional[float]


class LoopV11(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    loop_family: LoopFamily
    trend_state: Optional[TrendState]
    trend_status: TrendStatus
    intensity_score: float = Field(ge=0, le=1)
    intensity_label: IntensityLabel
    last_seen: datetime
    recently_changed: bool
    icon_key: str
    reflection_line: str
    action_label: str
    pattern_tags: List[str]
    scoring_context: Optional[ScoringContext] = None

    @model_validator(mode="after")
    def _null_trend_only_with_insufficient_history(self) -> "LoopV11":
        if (self.trend_state is None) != (self.trend_status == "insufficient_history"):
            raise ValueError(
                "trend_state is null exactly when trend_status is insufficient_history"
            )
        return self


class MotifSession(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    id: str
    motif_id: str
    expires_at: datetime


class SnapshotV11(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    snapshot_id: str
    config_version: str
    generated_at: datetime
    observed_through: Optional[datetime]
    status: SnapshotStatus
    analysis_status: AnalysisStatus
    motif_session: Optional[MotifSession]
    loops: List[LoopV11] = Field(max_length=6)

    @model_validator(mode="after")
    def _status_consistent(self) -> "SnapshotV11":
        if self.status != "ready" and self.loops:
            raise ValueError(f"status {self.status!r} must have no loops")
        families = [loop.loop_family for loop in self.loops]
        if len(set(families)) != len(families):
            raise ValueError("one object per family")
        return self
