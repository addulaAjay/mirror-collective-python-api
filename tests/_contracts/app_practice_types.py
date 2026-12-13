"""Committed mirror of the app's rr-1.1 practice wire types.

Source: mirror_collective_app/MirrorCollectiveApp/src/features/reflection-room/
v11/types.ts and client.ts, plus src/constants/config/config.ts endpoints.
tests/test_practice_contract.py checks the live backend against this mirror,
and, when the app checkout is available, checks this mirror against the app
files so the two repos cannot drift silently.
"""

from __future__ import annotations

from typing import Dict, Tuple

# interface name → {field: TypeScript type text}
INTERFACES: Dict[str, Dict[str, str]] = {
    "RecommendPracticeRequestV11": {
        "snapshot_id": "string",
        "loop_family": "LoopFamily",
        "trend_state": "TrendState | null",
        "source_screen": "SourceScreen",
    },
    "PracticeV11": {
        "id": "string",
        "title": "string",
        "type": "string",
        "duration_sec": "number",
        "steps": "string[]",
    },
    "RecommendPracticeResponseV11": {
        "recommendation_id": "string",
        "snapshot_id": "string",
        "loop_family": "LoopFamily",
        "trend_state": "TrendState | null",
        "config_version": "string",
        "practice": "PracticeV11",
    },
    "CompletePracticeRequestV11": {
        "completion_event_id": "string",
        "recommendation_id": "string",
        "snapshot_id": "string",
        "practice_id": "string",
        "source_screen": "SourceScreen",
        "helpful": "boolean | null",
    },
    "CompletePracticeResponseV11": {
        "completion_id": "string",
        "completed_at": "string",
    },
}

SOURCE_SCREENS: Tuple[str, ...] = ("mirror_moment",)

# client.ts KNOWN_CODES: the backend `error` values the screens branch on.
KNOWN_CODES: Tuple[str, ...] = (
    "stale_snapshot",
    "cooldown_active",
    "no_eligible_practice",
    "invalid_quiz_answer",
    # B7 practice codes (app practiceErrors.ts handles each).
    "write_in_progress",
    "family_not_in_snapshot",
    "trend_mismatch",
    "recommendation_not_found",
    "recommendation_mismatch",
    "completion_not_found",
    "idempotency_conflict",
    "idempotency_key_required",
    "invalid_idempotency_key",
    "idempotency_key_mismatch",
)

# config.ts REFLECTION_ROOM endpoints used by the practice client.
ENDPOINTS: Dict[str, str] = {
    "RECOMMEND_PRACTICE": "/api/echo/recommend-practice",
    "PRACTICE_COMPLETE": "/api/practice/complete",
    "PRACTICE_FEEDBACK": "/api/practice/completions/{completion_id}/feedback",
}

# The app's ErrorEnvelope fields (client.ts).
ERROR_ENVELOPE_FIELDS: Tuple[str, ...] = ("error", "message", "next_eligible_at")
