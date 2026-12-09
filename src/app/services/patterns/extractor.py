"""rr-1.1 chat/reflection pattern extractor (handoff V1.1 §2 stage 2, §3–4).

Turns one saved, user-authored source version into ``ObservationRecord`` rows
plus a ``SourceRecord`` marker, ready for
``PatternObservationRepo.save_source_result``. It is not wired to chat here;
the capture pipeline (SQS consumer) calls ``extract`` asynchronously.

Guarantees:
  * gpt-4o-mini via the shared ``OpenAIService`` with strict JSON-schema
    output, temperature 0, a per-attempt timeout and a bounded retry
  * every observation passes ``extraction_validation`` (enums, ranges, span
    is a substring of the source, quoted/historical/hypothetical rules,
    confidence gate from ``scoring.rr-1.1.yaml``)
  * a failure is a processing error: the result carries a ``status="error"``
    source record and NO observations — never a zero-strength observation
  * logs carry ids, versions, counts and reason codes, never user text
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, FrozenSet, Literal, Optional, Tuple

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ...models.pattern_observation import ObservationRecord, SourceRecord, SourceType
from ..openai_service import ChatMessage
from ..reflection.motif_mapper import to_handoff_motif_id
from ..reflection.motif_mapping_loader import load_motif_mapping
from .config import ScoringConfig, load_scoring_config
from .extraction_prompt import SYSTEM_PROMPT, build_user_message
from .extraction_schema import response_format
from .extraction_validation import (
    Candidate,
    MalformedExtraction,
    Rejection,
    parse_payload,
    validate_observations,
)

logger = logging.getLogger(__name__)

# Bump together with any prompt/schema/validation change and re-record the
# eval set (scripts/eval_pattern_extractor.py --record).
EXTRACTOR_VERSION = "rr-1.1"

ERROR_TIMEOUT = "timeout"
ERROR_MODEL = "model_error"
ERROR_MALFORMED = "malformed_output"


@dataclass(frozen=True)
class ExtractorSettings:
    model: str = "gpt-4o-mini"
    temperature: float = 0.0
    max_tokens: int = 900
    timeout_seconds: float = 15.0
    max_attempts: int = 2
    retry_backoff_seconds: float = 0.5
    max_source_chars: int = 4000
    max_context_turns: int = 6
    max_context_chars: int = 2000


class ContextTurn(BaseModel):
    """An earlier turn shown for meaning only; never a source of evidence."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    role: Literal["user", "assistant"]
    text: str


class ExtractionSource(BaseModel):
    """One saved, user-authored source version to analyse."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    user_id: str = Field(min_length=1)
    source_id: str = Field(min_length=1)
    source_version: int = Field(ge=1)
    source_type: SourceType
    observed_at: datetime
    text: str
    context: Tuple[ContextTurn, ...] = ()

    @field_validator("observed_at")
    @classmethod
    def _aware(cls, v: datetime) -> datetime:
        if v.tzinfo is None:
            raise ValueError("observed_at must be timezone-aware")
        return v.astimezone(timezone.utc)


@dataclass(frozen=True)
class ExtractionResult:
    source: SourceRecord
    observations: Tuple[ObservationRecord, ...]
    rejected: Tuple[Rejection, ...]
    attempts: int

    @property
    def ok(self) -> bool:
        return self.source.status == "complete"


def default_excluded_tags() -> FrozenSet[str]:
    """Quiz motif ids (V1 and handoff spellings): never valid pattern tags."""
    ids = {entry.motif_id for entry in load_motif_mapping().all_entries()}
    return frozenset(ids | {to_handoff_motif_id(i) for i in ids})


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class PatternExtractor:
    def __init__(
        self,
        openai_service: Any,
        *,
        settings: ExtractorSettings = ExtractorSettings(),
        scoring_config: Optional[ScoringConfig] = None,
        excluded_tags: Optional[FrozenSet[str]] = None,
        clock: Callable[[], datetime] = _utcnow,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self._openai = openai_service
        self._settings = settings
        self._config = scoring_config or load_scoring_config()
        self._excluded_tags = (
            excluded_tags if excluded_tags is not None else default_excluded_tags()
        )
        self._clock = clock
        self._sleep = sleep

    # ── public ───────────────────────────────────────────────────────────

    async def extract(self, source: ExtractionSource) -> ExtractionResult:
        """Analyse one source version. Never raises for model failures."""
        text = source.text[: self._settings.max_source_chars]
        if not text.strip():
            return self._complete(source, (), (), attempts=0)

        items, error_code, attempts = await self._call_with_retry(source, text)
        if error_code is not None or items is None:
            return self._failed(source, error_code or ERROR_MODEL, attempts)

        outcome = validate_observations(
            items,
            text,
            min_confidence=self._config.min_confidence,
            excluded_tags=self._excluded_tags,
        )
        return self._complete(source, outcome.accepted, outcome.rejected, attempts)

    # ── model call ───────────────────────────────────────────────────────

    def _messages(self, source: ExtractionSource, text: str) -> list[ChatMessage]:
        s = self._settings
        turns = source.context[-s.max_context_turns :] if s.max_context_turns else ()
        context = [(t.role, t.text[: s.max_context_chars]) for t in turns]
        return [
            ChatMessage("system", SYSTEM_PROMPT),
            ChatMessage("user", build_user_message(text, context)),
        ]

    async def _call_once(self, messages: list[ChatMessage]) -> str:
        s = self._settings
        return str(
            await asyncio.wait_for(
                self._openai.send_with_overrides_async(
                    messages=messages,
                    model=s.model,
                    temperature=s.temperature,
                    max_tokens=s.max_tokens,
                    response_format=response_format(),
                ),
                timeout=s.timeout_seconds,
            )
        )

    async def _call_with_retry(
        self, source: ExtractionSource, text: str
    ) -> Tuple[Optional[list[Any]], Optional[str], int]:
        """(observation items, None, attempts) or (None, error code, attempts)."""
        messages = self._messages(source, text)
        error_code: Optional[str] = None
        attempt = 0
        for attempt in range(1, self._settings.max_attempts + 1):
            if attempt > 1:
                await self._sleep(self._settings.retry_backoff_seconds * (attempt - 1))
            try:
                return parse_payload(await self._call_once(messages)), None, attempt
            except asyncio.TimeoutError:
                error_code = ERROR_TIMEOUT
            except MalformedExtraction:
                error_code = ERROR_MALFORMED
            except Exception as exc:  # noqa: BLE001 — any model failure is retryable
                error_code = ERROR_MODEL
                logger.warning(
                    "pattern extraction model call failed: source=%s v%d "
                    "attempt=%d error_type=%s",
                    source.source_id,
                    source.source_version,
                    attempt,
                    type(exc).__name__,
                )
                continue
            logger.warning(
                "pattern extraction attempt failed: source=%s v%d attempt=%d code=%s",
                source.source_id,
                source.source_version,
                attempt,
                error_code,
            )
        return None, error_code, attempt

    # ── results ──────────────────────────────────────────────────────────

    def _record(self, source: ExtractionSource, c: Candidate) -> ObservationRecord:
        return ObservationRecord(
            user_id=source.user_id,
            source_id=source.source_id,
            source_version=source.source_version,
            source_type=source.source_type,
            observed_at=source.observed_at,
            loop_family=c.loop_family,  # type: ignore[arg-type]
            raw_level=c.raw_level,
            confidence=c.confidence,
            evidence_start=c.evidence_start,
            evidence_end=c.evidence_end,
            pattern_tags=list(c.pattern_tags),
            rationale=c.rationale,
            extractor_version=EXTRACTOR_VERSION,
            config_version=self._config.version,
        )

    def _source_record(
        self, source: ExtractionSource, status: str, count: int, error_code: str = ""
    ) -> SourceRecord:
        return SourceRecord(
            user_id=source.user_id,
            source_id=source.source_id,
            source_version=source.source_version,
            source_type=source.source_type,
            observed_at=source.observed_at,
            status=status,  # type: ignore[arg-type]
            observation_count=count,
            extractor_version=EXTRACTOR_VERSION,
            processed_at=self._clock(),
            error_code=error_code,
        )

    def _complete(
        self,
        source: ExtractionSource,
        accepted: Tuple[Candidate, ...],
        rejected: Tuple[Rejection, ...],
        attempts: int,
    ) -> ExtractionResult:
        observations = tuple(self._record(source, c) for c in accepted)
        logger.info(
            "pattern extraction complete: source=%s v%d extractor=%s accepted=%s "
            "rejected=%s attempts=%d",
            source.source_id,
            source.source_version,
            EXTRACTOR_VERSION,
            [o.loop_family for o in observations],
            [(r.loop_family, r.reason) for r in rejected],
            attempts,
        )
        return ExtractionResult(
            source=self._source_record(source, "complete", len(observations)),
            observations=observations,
            rejected=rejected,
            attempts=attempts,
        )

    def _failed(
        self, source: ExtractionSource, error_code: str, attempts: int
    ) -> ExtractionResult:
        logger.error(
            "pattern extraction failed: source=%s v%d extractor=%s code=%s "
            "attempts=%d (no observation stored)",
            source.source_id,
            source.source_version,
            EXTRACTOR_VERSION,
            error_code,
            attempts,
        )
        return ExtractionResult(
            source=self._source_record(source, "error", 0, error_code),
            observations=(),
            rejected=(),
            attempts=attempts,
        )
