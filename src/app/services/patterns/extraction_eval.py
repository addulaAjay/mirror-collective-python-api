"""Reviewed example set for the rr-1.1 extractor (handoff V1.1 §4, §16).

The handoff requires classifier examples reviewed by a human to be kept as
regression cases. A case is team-authored text plus what a reviewer expects:

  * ``required``: families that must be accepted, each with a level range
  * ``allowed``: families that may be accepted (e.g. an explicit level 0
    after negation) but need not be
  * anything else accepted is a failure (a false pattern)

``recorded`` holds a raw model response: a live recording captured by the
eval script, or a hand-authored reference labelled ``REFERENCE_MODEL``.
``replay_case`` feeds it back through the real extractor so the offline test
exercises prompt building, parsing, validation and record mapping.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .contract import LoopFamily
from .extractor import (
    ContextTurn,
    ExtractionResult,
    ExtractionSource,
    ExtractorSettings,
    PatternExtractor,
)

Category = Literal[
    "positive",
    "negative",
    "quoted",
    "negated",
    "historical",
    "hypothetical",
    "ambiguous",
    "agency_positive",
    "multi",
    "context",
]

# ``recorded.model`` for a hand-authored reference response (not a model
# recording). The live eval script replaces these with real recordings.
REFERENCE_MODEL = "reference-hand-authored"

# Fixed metadata for replay; the eval only judges classification.
_EVAL_OBSERVED_AT = datetime(2026, 9, 28, 12, 0, tzinfo=timezone.utc)


class LevelRange(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    min: int = Field(ge=0, le=4)
    max: int = Field(ge=0, le=4)

    @model_validator(mode="after")
    def _ordered(self) -> "LevelRange":
        if self.min > self.max:
            raise ValueError("min must be <= max")
        return self


class Expectation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    required: Dict[LoopFamily, LevelRange] = Field(default_factory=dict)
    allowed: Dict[LoopFamily, LevelRange] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _disjoint(self) -> "Expectation":
        if set(self.required) & set(self.allowed):
            raise ValueError("a family is either required or allowed, not both")
        return self


class Recorded(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    model: str
    extractor_version: str
    recorded_at: str
    response: str


class EvalCase(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    id: str = Field(pattern=r"^[a-z0-9_]+$")
    category: Category
    source_text: str = Field(min_length=1)
    context: Tuple[ContextTurn, ...] = ()
    expect: Expectation
    note: str = ""
    recorded: Optional[Recorded] = None


class EvalSet(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    version: str
    review_status: str
    cases: Tuple[EvalCase, ...]


def load_eval_set(path: Path) -> EvalSet:
    return EvalSet.model_validate(json.loads(path.read_text(encoding="utf-8")))


def save_eval_set(path: Path, eval_set: EvalSet) -> None:
    data = eval_set.model_dump(mode="json", exclude_none=True)
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def case_source(case: EvalCase) -> ExtractionSource:
    return ExtractionSource(
        user_id="eval-user",
        source_id=f"eval_{case.id}",
        source_version=1,
        source_type="chat",
        observed_at=_EVAL_OBSERVED_AT,
        text=case.source_text,
        context=case.context,
    )


class _ReplayService:
    """Stands in for OpenAIService and returns one recorded response."""

    def __init__(self, response: str):
        self._response = response

    async def send_with_overrides_async(self, **_kwargs: Any) -> str:
        return self._response


async def _no_sleep(_seconds: float) -> None:
    return None


async def replay_case(case: EvalCase) -> ExtractionResult:
    if case.recorded is None:
        raise ValueError(f"case {case.id} has no recorded response")
    extractor = PatternExtractor(
        _ReplayService(case.recorded.response),
        settings=ExtractorSettings(max_attempts=1),
        sleep=_no_sleep,
    )
    return await extractor.extract(case_source(case))


def check_case(case: EvalCase, result: ExtractionResult) -> List[str]:
    """Human-readable failures; empty when the result meets the expectation."""
    if not result.ok:
        return [f"extraction failed: {result.source.error_code}"]
    got = {o.loop_family: o.raw_level for o in result.observations}
    expect = case.expect
    failures: List[str] = []
    for family, levels in expect.required.items():
        if family not in got:
            failures.append(f"missing required {family}")
        elif not levels.min <= got[family] <= levels.max:
            failures.append(
                f"{family} level {got[family]} outside {levels.min}-{levels.max}"
            )
    for family, level in got.items():
        if family in expect.required:
            continue
        allowed = expect.allowed.get(family)
        if allowed is None:
            failures.append(f"unexpected {family} (level {level})")
        elif not allowed.min <= level <= allowed.max:
            failures.append(
                f"{family} level {level} outside allowed {allowed.min}-{allowed.max}"
            )
    return failures
