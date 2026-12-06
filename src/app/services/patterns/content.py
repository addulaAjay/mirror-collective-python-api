"""Loader for ``data/patterns/content.rr-1.1.yaml`` (handoff §7, §10, §14)."""

from __future__ import annotations

from functools import lru_cache
from typing import Collection, Dict, Optional, Tuple

from pydantic import BaseModel, ConfigDict, model_validator

from ..reflection import _config_io
from .config import FAMILIES

_DEFAULT_RELATIVE_PATH = "src/app/data/patterns/content.rr-1.1.yaml"
_ENV_VAR = "PATTERN_CONTENT_PATH"
TRENDS = ("rising", "steady", "softening")
_REQUIRED_MESSAGES = (
    "building_history",
    "insufficient_evidence",
    "stale",
    "no_active",
    "practice_saved",
)


class LineAndLabel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    line: str
    label: str


class FirstObserved(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    line: str
    labels: Dict[str, str]


class PatternContent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    version: str
    icon_keys: Dict[str, str]
    trends: Dict[str, Dict[str, LineAndLabel]]
    first_observed: FirstObserved
    messages: Dict[str, str]

    @model_validator(mode="after")
    def _complete(self) -> "PatternContent":
        coverage: Tuple[Tuple[str, Collection[str]], ...] = (
            ("icon_keys", self.icon_keys.keys()),
            ("trends", self.trends.keys()),
            ("first_observed.labels", self.first_observed.labels.keys()),
        )
        for name, keys in coverage:
            if set(keys) != set(FAMILIES):
                raise ValueError(f"{name} must cover exactly {FAMILIES}")
        for family, by_trend in self.trends.items():
            if set(by_trend) != set(TRENDS):
                raise ValueError(f"trends.{family} must cover exactly {TRENDS}")
        missing = set(_REQUIRED_MESSAGES) - set(self.messages)
        if missing:
            raise ValueError(f"messages missing {sorted(missing)}")
        return self

    @property
    def first_observed_labels(self) -> Dict[str, str]:
        return dict(self.first_observed.labels)

    def resolve(self, family: str, trend_state: Optional[str]) -> Tuple[str, str]:
        """(reflection_line, action_label). trend_state None = Building history.

        Raises KeyError for an unknown family or trend so invalid data is never
        coerced to an emotional label (handoff §14).
        """
        if family not in self.trends:
            raise KeyError(f"unknown family {family!r}")
        if trend_state is None:
            return self.first_observed.line, self.first_observed.labels[family]
        if trend_state not in TRENDS:
            raise KeyError(f"unknown trend {trend_state!r}")
        entry = self.trends[family][trend_state]
        return entry.line, entry.label


@lru_cache(maxsize=1)
def load_content() -> PatternContent:
    return _config_io.load_yaml_with_model(
        _ENV_VAR, _DEFAULT_RELATIVE_PATH, PatternContent
    )


_config_io.register_clear(load_content.cache_clear)
