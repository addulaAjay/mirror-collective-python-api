"""Loader for ``data/patterns/practice.rr-1.1.yaml`` (handoff §11, §12).

Validates that the matrix is complete (six families × rising/steady/softening/
building_history), every pool id exists in the catalog, and the breath tags
are exactly the four practices §11 names, so a config typo fails at load time
instead of serving the wrong practice.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Dict, Literal, Tuple

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..reflection import _config_io
from .config import FAMILIES

_DEFAULT_RELATIVE_PATH = "src/app/data/patterns/practice.rr-1.1.yaml"
_ENV_VAR = "PATTERN_PRACTICE_CONFIG_PATH"

# §11: "no_breathwork excludes breath_4_6, breath_box_4, heart_hand_breath and
# posture_reset because their instructions explicitly use breath."
BREATH_PRACTICES: Tuple[str, ...] = (
    "breath_4_6",
    "breath_box_4",
    "heart_hand_breath",
    "posture_reset",
)

PracticeType = Literal["breath", "somatic", "cognitive", "action", "reflection"]


class CatalogPractice(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    title: str = Field(min_length=1)
    type: PracticeType
    breath: bool
    duration_sec: int = Field(gt=0)
    steps: Tuple[str, ...] = Field(min_length=1)


class FamilyRow(BaseModel):
    """One row of the §11 family table."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    rising: str
    steady: str
    softening: str
    building_history: str
    cooldown_hours: int = Field(gt=0)

    def pools(self) -> Tuple[str, ...]:
        return (self.rising, self.steady, self.softening, self.building_history)


class RankingConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    vote_weight: float = Field(gt=0)
    vote_half_life_days: float = Field(gt=0)
    recent_use_penalty: float = Field(ge=0)
    recent_use_days: int = Field(gt=0)
    time_of_day_enabled: bool
    time_of_day_weight: float = Field(ge=0)


class PracticeConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    version: str
    pools: Dict[str, Tuple[str, ...]]
    families: Dict[str, FamilyRow]
    agency_low_pool: str
    ranking: RankingConfig
    recommendation_ttl_days: int = Field(gt=0)
    history_days: int = Field(gt=0)
    catalog: Dict[str, CatalogPractice]

    @model_validator(mode="after")
    def _complete(self) -> "PracticeConfig":
        if set(self.families) != set(FAMILIES):
            raise ValueError(f"families must cover exactly {FAMILIES}")
        referenced = {p for row in self.families.values() for p in row.pools()}
        referenced.add(self.agency_low_pool)
        missing_pools = referenced - set(self.pools)
        if missing_pools:
            raise ValueError(f"unknown pools {sorted(missing_pools)}")
        for name, ids in self.pools.items():
            if not ids or len(set(ids)) != len(ids):
                raise ValueError(f"pool {name} must list distinct practice ids")
            unknown = set(ids) - set(self.catalog)
            if unknown:
                raise ValueError(f"pool {name} has unknown practices {sorted(unknown)}")
        longest_cooldown_h = max(r.cooldown_hours for r in self.families.values())
        if self.history_days * 24 < longest_cooldown_h:
            raise ValueError("history_days must cover the longest cooldown")
        if self.history_days < self.ranking.recent_use_days:
            raise ValueError("history_days must cover ranking.recent_use_days")
        tagged = {pid for pid, p in self.catalog.items() if p.breath}
        if tagged != set(BREATH_PRACTICES):
            raise ValueError(f"breath tags must be exactly {BREATH_PRACTICES}")
        return self


@lru_cache(maxsize=1)
def load_practice_config() -> PracticeConfig:
    return _config_io.load_yaml_with_model(
        _ENV_VAR, _DEFAULT_RELATIVE_PATH, PracticeConfig
    )


_config_io.register_clear(load_practice_config.cache_clear)
