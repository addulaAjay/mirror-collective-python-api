"""Physical names of the stage's DynamoDB tables, SQS queues and S3 buckets.

These used to be 24 separate Lambda environment variables (~1.9 KB), which
left about 98 bytes under Lambda's 4 KB environment limit and made a deploy
fail outright on 2026-11-08. They are now derived from two variables,
SERVICE_NAME and STAGE, using the same patterns serverless.yml uses to
create the resources.

Resolution order for each name:
  1. its own env var, if set and non-empty (tests, local dev, one-offs);
  2. the stage pattern below, if SERVICE_NAME and STAGE are both set;
  3. the caller's local default (DynamoDB Local / moto names).

Keep the patterns in sync with `custom.names` in serverless.yml. tests/test_resource_names.py pins them to the live
production-v2 names.
"""

import os
from types import MappingProxyType
from typing import Mapping

# "{service}" and "{stage}" are substituted. Note the conversations table
# carries a historical "-v2" suffix after the stage.
_PATTERNS: Mapping[str, str] = MappingProxyType(
    {
        "DYNAMODB_USERS_TABLE": "{service}-users-{stage}",
        "DYNAMODB_ACTIVITY_TABLE": "{service}-activity-{stage}",
        "DYNAMODB_CONVERSATIONS_TABLE": "{service}-conversations-{stage}-v2",
        "DYNAMODB_MESSAGES_TABLE": "{service}-messages-{stage}",
        "DYNAMODB_ARCHETYPE_PROFILES_TABLE": "{service}-archetype-profiles-{stage}",
        "DYNAMODB_MIRROR_MOMENTS_TABLE": "{service}-mirror-moments-{stage}",
        "DYNAMODB_PATTERN_LOOPS_TABLE": "{service}-pattern-loops-{stage}",
        "DYNAMODB_QUIZ_RESULTS_TABLE": "{service}-quiz-results-{stage}",
        "DYNAMODB_QUIZ_QUESTIONS_TABLE": "{service}-quiz-questions-{stage}",
        "DYNAMODB_DEVICE_TOKENS_TABLE": "{service}-device-tokens-{stage}",
        "DYNAMODB_SOUL_PINGS_TABLE": "{service}-soul-pings-{stage}",
        "DYNAMODB_ECHOES_TABLE": "{service}-echoes-{stage}",
        "DYNAMODB_RECIPIENTS_TABLE": "{service}-recipients-{stage}",
        "DYNAMODB_GUARDIANS_TABLE": "{service}-guardians-{stage}",
        "DYNAMODB_IDEMPOTENCY_TABLE": "{service}-idempotency-{stage}",
        "DYNAMODB_SUBSCRIPTIONS_TABLE": "{service}-subscriptions-{stage}",
        "DYNAMODB_SUBSCRIPTION_EVENTS_TABLE": "{service}-subscription-events-{stage}",
        "DYNAMODB_REFLECTION_SESSIONS_TABLE": "{service}-reflection-sessions-{stage}",
        "DYNAMODB_ECHO_LOOP_STATE_TABLE": "{service}-echo-loop-state-{stage}",
        "DYNAMODB_PATTERN_OBSERVATIONS_TABLE": "{service}-pattern-observations-{stage}",
        "DYNAMODB_PATTERN_SNAPSHOTS_TABLE": "{service}-pattern-snapshots-{stage}",
        "DYNAMODB_PRACTICE_COMPLETIONS_TABLE": (
            "{service}-practice-completions-{stage}"
        ),
        "DYNAMODB_PRACTICE_RECORDS_TABLE": "{service}-practice-records-{stage}",
        "DYNAMODB_USER_PERSONALIZATION_TABLE": (
            "{service}-user-personalization-{stage}"
        ),
        "DYNAMODB_LIFE_ANCHORS_TABLE": "{service}-life-anchors-{stage}",
        # Mirror Pledge V2
        "DYNAMODB_PLEDGE_CYCLES_TABLE": "{service}-pledge-cycles-{stage}",
        "DYNAMODB_PLEDGE_VOTES_TABLE": "{service}-pledge-votes-{stage}",
        "SQS_PATTERN_CAPTURE_QUEUE": "{service}-pattern-capture-{stage}",
        "SQS_ACCOUNT_ERASURE_QUEUE": "{service}-account-erasure-{stage}",
        "ECHO_MEDIA_BUCKET": "mirror-collective-vault-storage-{stage}",
        "EMAIL_ASSETS_BUCKET": "mirror-collective-email-assets-{stage}",
    }
)

KNOWN_NAMES = frozenset(_PATTERNS)


def resource_name(key: str, local_default: str) -> str:
    """Return the physical name for ``key`` (e.g. ``"DYNAMODB_USERS_TABLE"``).

    Raises KeyError for an unregistered key, so a typo fails loudly at
    startup instead of quietly falling back to a local default in prod.
    """
    pattern = _PATTERNS[key]

    override = os.getenv(key)
    if override:
        return override

    service = os.getenv("SERVICE_NAME")
    stage = os.getenv("STAGE")
    if service and stage:
        return pattern.format(service=service, stage=stage)

    return local_default


def name_for_stage(key: str, service: str, stage: str) -> str:
    """Physical name of ``key`` in an explicit stage, ignoring the environment.

    For operator tooling that addresses two stages at once (e.g. the tester
    migration reads production and writes staging). Raises KeyError for an
    unregistered key.
    """
    return _PATTERNS[key].format(service=service, stage=stage)
