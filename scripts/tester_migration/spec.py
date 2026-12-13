"""What the tester migration copies, and the guard that keeps it off production.

Every DynamoDB table declared in serverless.yml must appear in exactly one of
COPY_TABLES, CHILD_TABLES or SKIPPED_TABLES (tests/test_tester_migration_spec.py
enforces this), so a new user-keyed table cannot be silently left behind.
"""

import re
from dataclasses import dataclass
from typing import Mapping, Optional, Tuple

from src.app.core.resource_names import name_for_stage

SERVICE = "mirror-collective-python-api"


@dataclass(frozen=True)
class TableSpec:
    """A table whose items for a user are found by ``user_id``.

    ``index`` is the GSI whose hash key is ``user_id``; None means the base
    table's hash key is ``user_id``.
    """

    key: str
    index: Optional[str] = None


COPY_TABLES: Tuple[TableSpec, ...] = (
    TableSpec("DYNAMODB_USERS_TABLE"),
    TableSpec("DYNAMODB_ACTIVITY_TABLE"),
    TableSpec("DYNAMODB_CONVERSATIONS_TABLE", "user-conversations-index"),
    TableSpec("DYNAMODB_ARCHETYPE_PROFILES_TABLE"),
    TableSpec("DYNAMODB_MIRROR_MOMENTS_TABLE"),
    TableSpec("DYNAMODB_PATTERN_LOOPS_TABLE"),
    TableSpec("DYNAMODB_QUIZ_RESULTS_TABLE", "user-quiz-index"),
    TableSpec("DYNAMODB_SOUL_PINGS_TABLE"),
    TableSpec("DYNAMODB_ECHOES_TABLE", "user-echoes-index"),
    TableSpec("DYNAMODB_RECIPIENTS_TABLE", "user-recipients-index"),
    TableSpec("DYNAMODB_GUARDIANS_TABLE", "user-guardians-index"),
    TableSpec("DYNAMODB_REFLECTION_SESSIONS_TABLE", "user_id-created_at-index"),
    TableSpec("DYNAMODB_ECHO_LOOP_STATE_TABLE"),
    # Pattern readings from the user's own chat (Reflection Room V1.1); they
    # belong with the chat history copied above.
    TableSpec("DYNAMODB_PATTERN_OBSERVATIONS_TABLE"),
    # Published snapshots derived from those observations.
    TableSpec("DYNAMODB_PATTERN_SNAPSHOTS_TABLE"),
    TableSpec("DYNAMODB_PRACTICE_COMPLETIONS_TABLE"),
    # rr-1.1 practice recommendations + completions (cooldowns, votes).
    TableSpec("DYNAMODB_PRACTICE_RECORDS_TABLE"),
    TableSpec("DYNAMODB_USER_PERSONALIZATION_TABLE"),
    TableSpec("DYNAMODB_LIFE_ANCHORS_TABLE"),
)

# Copied through a parent rather than by user_id.
CHILD_TABLES: Mapping[str, str] = {
    "DYNAMODB_MESSAGES_TABLE": "copied per conversation_id of the user's conversations",
}

SKIPPED_TABLES: Mapping[str, str] = {
    "DYNAMODB_DEVICE_TOKENS_TABLE": (
        "re-registered on first launch; the beta app uses a different APNs topic"
    ),
    "DYNAMODB_SUBSCRIPTIONS_TABLE": (
        "Apple purchases belong to the prod bundle id; testers re-subscribe in "
        "sandbox in the beta app"
    ),
    "DYNAMODB_SUBSCRIPTION_EVENTS_TABLE": "history of the skipped subscriptions",
    "DYNAMODB_IDEMPOTENCY_TABLE": "24 h request-replay cache, not user data",
    "DYNAMODB_QUIZ_QUESTIONS_TABLE": "not user data; unused (quiz is bundled)",
    "DYNAMODB_PLEDGE_CYCLES_TABLE": "operator-managed per stage, not user data",
    "DYNAMODB_PLEDGE_VOTES_TABLE": (
        "votes belong to production cycles, which do not exist in staging; "
        "keyed by cycle_id, not user_id"
    ),
}

# echoes/ = echo media, profiles/ = recipient pictures, user_profiles/ = own
# avatar (echo_service upload keys). transcoded/<echo_id>/ is handled per echo.
USER_MEDIA_PREFIXES: Tuple[str, ...] = (
    "echoes/{sub}/",
    "profiles/{sub}/",
    "user_profiles/{sub}/",
)
TRANSCODED_PREFIX = "transcoded/{echo_id}/"


def stage_name(key: str, stage: str) -> str:
    return name_for_stage(key, SERVICE, stage)


class SafeTarget:
    """Refuses any write whose table or bucket name is not the target stage's.

    Production is never a valid target. Names must carry the stage as a
    whole dash-separated segment (``…-staging`` or ``…-staging-v2``).
    """

    def __init__(self, stage: str) -> None:
        if stage.startswith("prod"):
            raise PermissionError(f"refusing to target production stage {stage!r}")
        self._pattern = re.compile(rf"-{re.escape(stage)}(-|$)")
        self.stage = stage

    def check(self, name: str) -> str:
        if "production" in name or not self._pattern.search(name):
            raise PermissionError(f"refusing to write to {name!r}")
        return name
