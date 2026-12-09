"""Deterministic evidence rules applied to extractor output (handoff V1.1 §3–4).

The model proposes; this module decides. An observation is accepted only if:
  * its shape is valid: family enum, raw_level 0–4 integer, confidence 0–1
  * its evidence quote is a real substring of the user's source text, so the
    stored span always points at what the user actually wrote
  * the quote is not wholly inside quotation marks (quoted speech)
  * the model marked it first-person and current/recent (not historical,
    hypothetical, or about someone else)
  * its confidence meets the configured gate (scoring.rr-1.1.yaml, ≥ 0.70)
  * it is the strongest-confidence observation for its family (≤ 1 per family)

Tags are normalised into the pattern-tag namespace: snake_case, at most five,
never a quiz motif id (§3: tags and motif ids are separate namespaces), and
``agency_low`` only on a constrained agency observation.

Rejections carry the item index, family and a reason code — never user text —
so they are safe to log.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, List, Optional, Sequence, Tuple

from pydantic import ValidationError

from .extraction_schema import ACCEPTED_TIME_FRAMES, ACCEPTED_VOICE, RawObservation

AGENCY_LOW_TAG = "agency_low"
MAX_TAGS = 5
MIN_QUOTE_CHARS = 3
RATIONALE_MAX_CHARS = 500
# Highest agency level that still counts as an explicitly constrained state.
_AGENCY_LOW_MAX_LEVEL = 1

_TAG_RE = re.compile(r"^[a-z][a-z0-9_]{1,39}$")
_FENCE_RE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL)
# 1:1 character substitutions only, so offsets in the folded text equal
# offsets in the original. Models often straighten typographic quotes.
_FOLD = str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"'})


class MalformedExtraction(ValueError):
    """The whole model response is unusable (not the expected JSON object)."""


@dataclass(frozen=True)
class Candidate:
    """An accepted observation, ready to map onto ``ObservationRecord``."""

    loop_family: str
    raw_level: int
    confidence: float
    evidence_start: int
    evidence_end: int
    pattern_tags: Tuple[str, ...]
    rationale: str


@dataclass(frozen=True)
class Rejection:
    index: int
    loop_family: Optional[str]
    reason: str


@dataclass(frozen=True)
class ValidationOutcome:
    accepted: Tuple[Candidate, ...]
    rejected: Tuple[Rejection, ...]


# ── payload ───────────────────────────────────────────────────────────────


def parse_payload(raw: str) -> List[Any]:
    """Return the ``observations`` list or raise ``MalformedExtraction``."""
    text = (raw or "").strip()
    fence = _FENCE_RE.match(text)
    if fence:
        text = fence.group(1).strip()
    if not text:
        raise MalformedExtraction("empty response")
    try:
        obj = json.loads(text)
    except json.JSONDecodeError as exc:
        raise MalformedExtraction("response is not JSON") from exc
    if not isinstance(obj, dict) or not isinstance(obj.get("observations"), list):
        raise MalformedExtraction("response has no observations list")
    return list(obj["observations"])


# ── spans ─────────────────────────────────────────────────────────────────


def locate_span(source: str, quote: str) -> Optional[Tuple[int, int]]:
    """First code-point span of ``quote`` in ``source`` (start incl., end excl.).

    Matching ignores surrounding whitespace and typographic-vs-straight quote
    marks; anything else must match exactly. None if absent or trivial.
    """
    needle = (quote or "").strip().translate(_FOLD)
    if len(needle) < MIN_QUOTE_CHARS:
        return None
    start = source.translate(_FOLD).find(needle)
    if start < 0:
        return None
    return start, start + len(needle)


def quoted_regions(text: str) -> Tuple[Tuple[int, int], ...]:
    """Spans of text enclosed in double quotation marks, marks included."""
    regions: List[Tuple[int, int]] = []
    straight_open: Optional[int] = None
    curly_open: Optional[int] = None
    for i, ch in enumerate(text):
        if ch == '"':
            if straight_open is None:
                straight_open = i
            else:
                regions.append((straight_open, i + 1))
                straight_open = None
        elif ch == "“":
            curly_open = i
        elif ch == "”" and curly_open is not None:
            regions.append((curly_open, i + 1))
            curly_open = None
    return tuple(sorted(regions))


def _inside_quotes(span: Tuple[int, int], regions: Sequence[Tuple[int, int]]) -> bool:
    start, end = span
    return any(rs <= start and end <= re_ for rs, re_ in regions)


# ── tags ──────────────────────────────────────────────────────────────────


def clean_tags(
    tags: Sequence[str], family: str, level: int, excluded: FrozenSet[str]
) -> Tuple[str, ...]:
    """Normalise tags into the pattern-tag namespace (see module docstring)."""
    agency_low_allowed = family == "agency" and level <= _AGENCY_LOW_MAX_LEVEL
    out: List[str] = []
    for tag in tags:
        norm = re.sub(r"[\s\-]+", "_", tag.strip().lower())
        if not _TAG_RE.match(norm) or norm in excluded or norm in out:
            continue
        if norm == AGENCY_LOW_TAG and not agency_low_allowed:
            continue
        out.append(norm)
    if family == "agency" and level == 0 and AGENCY_LOW_TAG not in out:
        out.insert(0, AGENCY_LOW_TAG)
    return tuple(out[:MAX_TAGS])


# ── observations ──────────────────────────────────────────────────────────


def _family_of(item: Any) -> Optional[str]:
    if isinstance(item, dict) and isinstance(item.get("loop_family"), str):
        return str(item["loop_family"])
    return None


def _check_one(
    item: Any,
    source: str,
    regions: Sequence[Tuple[int, int]],
    min_confidence: float,
    excluded_tags: FrozenSet[str],
) -> Tuple[Optional[Candidate], Optional[str]]:
    """(candidate, None) if accepted, else (None, reason)."""
    try:
        raw = RawObservation.model_validate(item)
    except ValidationError:
        return None, "invalid"
    if raw.voice != ACCEPTED_VOICE:
        return None, "not_first_person"
    if raw.time_frame not in ACCEPTED_TIME_FRAMES:
        return None, "not_current"
    span = locate_span(source, raw.evidence_quote)
    if span is None:
        return None, "span_not_found"
    if _inside_quotes(span, regions):
        return None, "span_quoted"
    if raw.confidence < min_confidence:
        return None, "low_confidence"
    candidate = Candidate(
        loop_family=raw.loop_family,
        raw_level=raw.raw_level,
        confidence=float(raw.confidence),
        evidence_start=span[0],
        evidence_end=span[1],
        pattern_tags=clean_tags(
            raw.pattern_tags, raw.loop_family, raw.raw_level, excluded_tags
        ),
        rationale=raw.rationale.strip()[:RATIONALE_MAX_CHARS],
    )
    return candidate, None


def validate_observations(
    items: Sequence[Any],
    source: str,
    *,
    min_confidence: float,
    excluded_tags: FrozenSet[str],
) -> ValidationOutcome:
    """Apply every evidence rule; keep at most one observation per family."""
    regions = quoted_regions(source)
    rejected: List[Rejection] = []
    best: Dict[str, Tuple[int, Candidate]] = {}
    for index, item in enumerate(items):
        candidate, reason = _check_one(
            item, source, regions, min_confidence, excluded_tags
        )
        if candidate is None:
            rejected.append(Rejection(index, _family_of(item), reason or "invalid"))
            continue
        family = candidate.loop_family
        held = best.get(family)
        if held is None:
            best[family] = (index, candidate)
        elif candidate.confidence > held[1].confidence:
            rejected.append(Rejection(held[0], family, "duplicate_family"))
            best[family] = (index, candidate)
        else:
            rejected.append(Rejection(index, family, "duplicate_family"))
    accepted = tuple(c for _, c in sorted(best.values(), key=lambda p: p[0]))
    rejected_sorted = tuple(sorted(rejected, key=lambda r: r.index))
    return ValidationOutcome(accepted=accepted, rejected=rejected_sorted)
