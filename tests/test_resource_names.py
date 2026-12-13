"""Resource names derived from SERVICE_NAME + STAGE.

The 22 DYNAMODB_* table names and the bucket names used to sit in the
Lambda environment, which left ~98 bytes under the 4 KB limit. They are now
derived in code. A wrong derivation would silently point production at a
table that does not exist (or worse, another stage's), so these tests pin
the exact names the live production-v2 Lambda used on 2026-12-06.
"""

import pytest

from src.app.core import resource_names
from src.app.core.resource_names import resource_name

SERVICE = "mirror-collective-python-api"

# Copied verbatim from the production-v2 api Lambda environment, 2026-12-06.
LIVE_PRODUCTION_V2 = {
    "DYNAMODB_ACTIVITY_TABLE": f"{SERVICE}-activity-production-v2",
    "DYNAMODB_ARCHETYPE_PROFILES_TABLE": f"{SERVICE}-archetype-profiles-production-v2",
    "DYNAMODB_CONVERSATIONS_TABLE": f"{SERVICE}-conversations-production-v2-v2",
    "DYNAMODB_DEVICE_TOKENS_TABLE": f"{SERVICE}-device-tokens-production-v2",
    "DYNAMODB_ECHOES_TABLE": f"{SERVICE}-echoes-production-v2",
    "DYNAMODB_ECHO_LOOP_STATE_TABLE": f"{SERVICE}-echo-loop-state-production-v2",
    # Reflection Room V1.1 — not yet deployed; added with its table.
    "DYNAMODB_PATTERN_OBSERVATIONS_TABLE": (
        f"{SERVICE}-pattern-observations-production-v2"
    ),
    "DYNAMODB_PATTERN_SNAPSHOTS_TABLE": f"{SERVICE}-pattern-snapshots-production-v2",
    "DYNAMODB_GUARDIANS_TABLE": f"{SERVICE}-guardians-production-v2",
    "DYNAMODB_IDEMPOTENCY_TABLE": f"{SERVICE}-idempotency-production-v2",
    "DYNAMODB_LIFE_ANCHORS_TABLE": f"{SERVICE}-life-anchors-production-v2",
    "DYNAMODB_MESSAGES_TABLE": f"{SERVICE}-messages-production-v2",
    "DYNAMODB_MIRROR_MOMENTS_TABLE": f"{SERVICE}-mirror-moments-production-v2",
    "DYNAMODB_PATTERN_LOOPS_TABLE": f"{SERVICE}-pattern-loops-production-v2",
    # Mirror Pledge V2 (B1) — not yet deployed; added with their tables.
    "DYNAMODB_PLEDGE_CYCLES_TABLE": f"{SERVICE}-pledge-cycles-production-v2",
    "DYNAMODB_PLEDGE_VOTES_TABLE": f"{SERVICE}-pledge-votes-production-v2",
    "DYNAMODB_PRACTICE_COMPLETIONS_TABLE": (
        f"{SERVICE}-practice-completions-production-v2"
    ),
    # Reflection Room V1.1 practice records — not yet deployed; added with
    # its table.
    "DYNAMODB_PRACTICE_RECORDS_TABLE": f"{SERVICE}-practice-records-production-v2",
    "DYNAMODB_QUIZ_QUESTIONS_TABLE": f"{SERVICE}-quiz-questions-production-v2",
    "DYNAMODB_QUIZ_RESULTS_TABLE": f"{SERVICE}-quiz-results-production-v2",
    "DYNAMODB_RECIPIENTS_TABLE": f"{SERVICE}-recipients-production-v2",
    "DYNAMODB_REFLECTION_SESSIONS_TABLE": (
        f"{SERVICE}-reflection-sessions-production-v2"
    ),
    "DYNAMODB_SOUL_PINGS_TABLE": f"{SERVICE}-soul-pings-production-v2",
    "DYNAMODB_SUBSCRIPTIONS_TABLE": f"{SERVICE}-subscriptions-production-v2",
    "DYNAMODB_SUBSCRIPTION_EVENTS_TABLE": (
        f"{SERVICE}-subscription-events-production-v2"
    ),
    "DYNAMODB_USERS_TABLE": f"{SERVICE}-users-production-v2",
    "DYNAMODB_USER_PERSONALIZATION_TABLE": (
        f"{SERVICE}-user-personalization-production-v2"
    ),
    # Reflection Room V1.1 capture queue — not yet deployed; added with it.
    "SQS_PATTERN_CAPTURE_QUEUE": f"{SERVICE}-pattern-capture-production-v2",
    # Account-erasure queue (Reflection Room §14) — not yet deployed; added
    # with it.
    "SQS_ACCOUNT_ERASURE_QUEUE": f"{SERVICE}-account-erasure-production-v2",
    "ECHO_MEDIA_BUCKET": "mirror-collective-vault-storage-production-v2",
    "EMAIL_ASSETS_BUCKET": "mirror-collective-email-assets-production-v2",
}


@pytest.fixture
def deployed(monkeypatch):
    """A deployed stage: SERVICE_NAME + STAGE set, no per-name overrides."""
    for key in LIVE_PRODUCTION_V2:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("SERVICE_NAME", SERVICE)

    def _stage(stage: str) -> None:
        monkeypatch.setenv("STAGE", stage)

    return _stage


def test_registry_covers_every_name_that_left_the_environment():
    assert set(resource_names.KNOWN_NAMES) == set(LIVE_PRODUCTION_V2)


@pytest.mark.parametrize("key,expected", sorted(LIVE_PRODUCTION_V2.items()))
def test_derives_the_live_production_v2_name(deployed, key, expected):
    deployed("production-v2")
    assert resource_name(key, "local-default") == expected


def test_staging_names_follow_the_same_pattern(deployed):
    deployed("staging")
    assert resource_name("DYNAMODB_USERS_TABLE", "users") == f"{SERVICE}-users-staging"
    assert (
        resource_name("DYNAMODB_CONVERSATIONS_TABLE", "conversations")
        == f"{SERVICE}-conversations-staging-v2"
    )
    assert (
        resource_name("ECHO_MEDIA_BUCKET", "bucket")
        == "mirror-collective-vault-storage-staging"
    )


def test_explicit_env_var_still_wins(deployed, monkeypatch):
    # Tests and local dev set these directly; that must keep working.
    deployed("production-v2")
    monkeypatch.setenv("DYNAMODB_USERS_TABLE", "users-local")
    assert resource_name("DYNAMODB_USERS_TABLE", "users") == "users-local"


def test_empty_env_var_does_not_count_as_an_override(deployed, monkeypatch):
    deployed("production-v2")
    monkeypatch.setenv("DYNAMODB_USERS_TABLE", "")
    assert resource_name("DYNAMODB_USERS_TABLE", "users") == (
        f"{SERVICE}-users-production-v2"
    )


def test_local_default_without_stage(monkeypatch):
    for var in ("SERVICE_NAME", "STAGE", "DYNAMODB_USERS_TABLE"):
        monkeypatch.delenv(var, raising=False)
    assert resource_name("DYNAMODB_USERS_TABLE", "users") == "users"


def test_unknown_key_is_a_programming_error(deployed):
    deployed("production-v2")
    with pytest.raises(KeyError):
        resource_name("DYNAMODB_TYPO_TABLE", "x")
