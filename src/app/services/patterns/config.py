"""Loader for ``data/patterns/scoring.rr-1.1.yaml`` (handoff §5)."""

from __future__ import annotations

from functools import lru_cache
from typing import List, Tuple

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..reflection import _config_io
from .contract import LoopFamily

_DEFAULT_RELATIVE_PATH = "src/app/data/patterns/scoring.rr-1.1.yaml"
_ENV_VAR = "PATTERN_SCORING_CONFIG_PATH"

FAMILIES: Tuple[LoopFamily, ...] = (
    "pressure",
    "overwhelm",
    "grief",
    "self_silencing",
    "agency",
    "transition",
)


class ScoringConfig(BaseModel):
    """Every number the scorer uses. Frozen so callers can't mutate it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    version: str
    families: List[str]
    window_days: int = Field(gt=0)
    recency_half_life_days: float = Field(gt=0)
    max_level: int = Field(gt=0)
    frequency_floor: float = Field(ge=0, le=1)
    frequency_full_days: int = Field(gt=0)
    min_days_for_trend: int = Field(gt=0)
    trend_threshold: float = Field(gt=0, lt=1)
    band_medium: float = Field(gt=0, lt=1)
    band_high: float = Field(gt=0, le=1)
    active_floor: float = Field(ge=0, le=1)
    freshness_days: int = Field(gt=0)
    agency_low_tag: str
    max_map_families: int = Field(gt=0)
    max_signature_families: int = Field(gt=0)
    min_confidence: float = Field(ge=0, le=1)
    # Analysis status / Retry (capture pipeline). Operational, not scoring:
    # they do not change any score, so they don't need a ``version`` bump.
    analysis_pending_timeout_minutes: int = Field(default=20, gt=0)
    analysis_retry_min_interval_seconds: int = Field(default=60, gt=0)
    analysis_retry_max_per_source: int = Field(default=3, ge=0)

    @model_validator(mode="after")
    def _check(self) -> "ScoringConfig":
        if tuple(self.families) != FAMILIES:
            raise ValueError(f"families must be exactly {FAMILIES}")
        if not self.band_medium < self.band_high:
            raise ValueError("band_medium must be below band_high")
        return self


@lru_cache(maxsize=1)
def load_scoring_config() -> ScoringConfig:
    return _config_io.load_yaml_with_model(
        _ENV_VAR, _DEFAULT_RELATIVE_PATH, ScoringConfig
    )


_config_io.register_clear(load_scoring_config.cache_clear)
