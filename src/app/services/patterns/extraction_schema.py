"""Structured output for the rr-1.1 pattern extractor (handoff V1.1 §4).

The model returns ``{"observations": [...]}`` through OpenAI strict JSON-schema
output. Numeric ranges are not expressed in the schema (strict mode does not
enforce them everywhere); ``RawObservation`` enforces them after parsing.

The model quotes its evidence instead of counting character offsets. The
validator locates that quote in the source and computes the start-inclusive,
end-exclusive code-point span the handoff stores.

Two fields exist only so backend code can enforce the evidence rules (§3)
rather than trusting the model's judgement alone:
  * ``time_frame``: only ``current`` or ``recent`` evidence is accepted
  * ``voice``: only the user's own first-person account is accepted
"""

from __future__ import annotations

import copy
from typing import Any, Dict, List, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictFloat, StrictInt

from .config import FAMILIES
from .contract import LoopFamily

TimeFrame = Literal["current", "recent", "past", "hypothetical"]
Voice = Literal["first_person", "quoted_speech", "about_others"]

TIME_FRAMES = ("current", "recent", "past", "hypothetical")
VOICES = ("first_person", "quoted_speech", "about_others")
ACCEPTED_TIME_FRAMES = frozenset({"current", "recent"})
ACCEPTED_VOICE = "first_person"

SCHEMA_NAME = "pattern_observations"

_OBSERVATION_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "loop_family",
        "raw_level",
        "confidence",
        "evidence_quote",
        "pattern_tags",
        "rationale",
        "time_frame",
        "voice",
    ],
    "properties": {
        "loop_family": {"type": "string", "enum": list(FAMILIES)},
        "raw_level": {
            "type": "integer",
            "description": "0-4 per the level rubric",
        },
        "confidence": {
            "type": "number",
            "description": "0-1 certainty that the evidence supports this",
        },
        "evidence_quote": {
            "type": "string",
            "description": "Exact, contiguous text copied from SOURCE",
        },
        "pattern_tags": {
            "type": "array",
            "items": {"type": "string"},
            "description": "0-5 short snake_case evidence tags",
        },
        "rationale": {
            "type": "string",
            "description": "One short sentence; do not quote the user",
        },
        "time_frame": {"type": "string", "enum": list(TIME_FRAMES)},
        "voice": {"type": "string", "enum": list(VOICES)},
    },
}

_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["observations"],
    "properties": {
        "observations": {"type": "array", "items": _OBSERVATION_SCHEMA},
    },
}


def response_format() -> Dict[str, Any]:
    """OpenAI ``response_format`` for strict structured output (a fresh copy)."""
    return {
        "type": "json_schema",
        "json_schema": {
            "name": SCHEMA_NAME,
            "strict": True,
            "schema": copy.deepcopy(_SCHEMA),
        },
    }


class RawObservation(BaseModel):
    """One model-proposed observation, before evidence rules are applied."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    loop_family: LoopFamily
    raw_level: StrictInt = Field(ge=0, le=4)
    confidence: StrictFloat | StrictInt = Field(ge=0, le=1)
    evidence_quote: str
    pattern_tags: List[str]
    rationale: str
    time_frame: TimeFrame
    voice: Voice
