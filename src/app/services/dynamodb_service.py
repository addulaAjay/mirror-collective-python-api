"""
DynamoDB service for user profile management
"""

import asyncio
import logging
import os
import time
from contextlib import AsyncExitStack
from datetime import datetime, timezone
from decimal import Decimal
from functools import lru_cache
from typing import Any, Dict, List, Optional, Tuple

import aioboto3
from botocore.config import Config
from botocore.exceptions import ClientError

from src.app.core.resource_names import resource_name

from ..core.exceptions import InternalServerError
from ..models.conversation import Conversation, ConversationMessage, key_themes_to_items
from ..models.soul_ping import SoulPing
from ..models.user_profile import UserProfile


def _floats_to_decimal(obj: Any) -> Any:
    """Recursively convert floats to Decimal for DynamoDB.

    boto3/DynamoDB rejects Python ``float`` ("Float types are not supported")
    and requires ``Decimal``. Applied on every write so numeric fields like a
    subscription's ``price_usd`` (9.99) or a profile's ``echo_vault_quota_gb``
    round-trip cleanly. ``Decimal(str(x))`` avoids binary-float artefacts.
    """
    if isinstance(obj, float):
        return Decimal(str(obj))
    if isinstance(obj, dict):
        return {k: _floats_to_decimal(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_floats_to_decimal(v) for v in obj]
    return obj


logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Quiz-questions in-process cache.
#
# `get_quiz_questions` runs a full table.scan(), but the contents are static
# configuration data that changes at deploy-time, not per-request. Caching the
# scan result for a few minutes at module scope avoids hammering DynamoDB on
# every request that touches the quiz flow.
#
# State is at module scope (not instance scope) so it survives Lambda container
# reuse across `lru_cache`-cleared singleton instances and is shared by all
# `DynamoDBService` clones that may end up in the same process during tests.
# ---------------------------------------------------------------------------
_QUIZ_CACHE: Optional[Tuple[float, List[Dict[str, Any]]]] = None
_QUIZ_CACHE_TTL: int = int(os.getenv("QUIZ_QUESTIONS_CACHE_TTL_SECONDS", "300"))
# Lock is allocated lazily inside `_get_quiz_cache_lock` because constructing
# `asyncio.Lock()` at module import time can bind it to whatever event loop
# happens to be current at import — on Lambda that's the synthetic loop
# Mangum spins up during init, NOT the loop that serves the request. Using a
# Lock bound to a dead loop raises "RuntimeError: ... attached to a different
# loop" the first time it's awaited.
_QUIZ_CACHE_LOCK: Optional[asyncio.Lock] = None


def _get_quiz_cache_lock() -> asyncio.Lock:
    global _QUIZ_CACHE_LOCK
    if _QUIZ_CACHE_LOCK is None:
        _QUIZ_CACHE_LOCK = asyncio.Lock()
    return _QUIZ_CACHE_LOCK


def _reset_quiz_cache_for_tests() -> None:
    """Test-only: clear the cache AND the lock so tests start fresh."""
    global _QUIZ_CACHE, _QUIZ_CACHE_LOCK
    _QUIZ_CACHE = None
    _QUIZ_CACHE_LOCK = None


# Timestamps that indicate a row is the one actually in use, newest first wins.
# Ordered by how directly each implies a live session.
_ACTIVITY_FIELDS = (
    "last_login_at",
    "last_subscription_check",
    "last_cognito_sync",
    "updated_at",
)


def _rank_profile_rows(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Order user rows sharing one email, most likely-live first.

    One address can map to several rows: deleting a Cognito user leaves its
    DynamoDB profile behind, and a later signup on the same address creates a
    second row with a new sub. Cognito enforces one account per email, so only
    one row is ever reachable by login — but the GSI returns them all, in no
    meaningful order.

    Ranks on activity rather than billing. Identity resolution should not
    depend on whether someone is paying, and a lapsed subscriber is still the
    right account. Rows with no timestamps at all sort last, so a malformed
    row can never hijack an address.
    """

    def key(row: Dict[str, Any]) -> tuple:
        latest = max(
            (str(row.get(f) or "") for f in _ACTIVITY_FIELDS),
            default="",
        )
        return (latest, str(row.get("created_at") or ""))

    return sorted(items, key=key, reverse=True)


class DynamoDBService:
    """
    Service for managing user profiles and activity in DynamoDB
    """

    def __init__(self):
        """Initialize DynamoDB service"""
        self.region = os.getenv("AWS_REGION", "us-east-1")
        self.users_table = resource_name("DYNAMODB_USERS_TABLE", "users")
        self.activity_table = resource_name("DYNAMODB_ACTIVITY_TABLE", "user_activity")
        self.conversations_table = resource_name(
            "DYNAMODB_CONVERSATIONS_TABLE", "conversations"
        )
        self.messages_table = resource_name(
            "DYNAMODB_MESSAGES_TABLE", "conversation_messages"
        )
        self.endpoint_url = os.getenv("DYNAMODB_ENDPOINT_URL")  # For local DynamoDB

        # MirrorGPT table configuration
        self.archetype_profiles_table = resource_name(
            "DYNAMODB_ARCHETYPE_PROFILES_TABLE", "user_archetype_profiles"
        )
        self.mirror_moments_table = resource_name(
            "DYNAMODB_MIRROR_MOMENTS_TABLE", "mirror_moments"
        )
        self.pattern_loops_table = resource_name(
            "DYNAMODB_PATTERN_LOOPS_TABLE", "pattern_loops"
        )
        self.quiz_results_table = resource_name(
            "DYNAMODB_QUIZ_RESULTS_TABLE", "archetype_quiz_results"
        )
        self.quiz_questions_table = resource_name(
            "DYNAMODB_QUIZ_QUESTIONS_TABLE", "quiz_questions"
        )
        self.device_tokens_table = resource_name(
            "DYNAMODB_DEVICE_TOKENS_TABLE", "user_device_tokens"
        )
        self.soul_pings_table = resource_name("DYNAMODB_SOUL_PINGS_TABLE", "soul_pings")

        # Initialize aioboto3 session
        self.session = aioboto3.Session()

        # Long-lived aioboto3 resource state. The aiobotocore client backing
        # the resource performs TLS handshakes, credential resolution, and
        # endpoint discovery on construction, so building one per call is
        # expensive at our throughput target. We lazily create a single
        # resource on first use and keep its async context manager open via
        # `AsyncExitStack` for the lifetime of this service instance (i.e. the
        # life of the Lambda container, thanks to the module-level singleton
        # factory at the bottom of this file).
        self._exit_stack: Optional[AsyncExitStack] = None
        self._resource: Any = None
        self._init_lock: asyncio.Lock = asyncio.Lock()

        # Log configuration
        target = "Local DynamoDB" if self.endpoint_url else "AWS DynamoDB"
        msg = (
            f"DynamoDB service initialized - Target: {target}, "
            f"Region: {self.region}, Users Table: {self.users_table}"
        )
        logger.info(msg)
        logger.info(f"MirrorGPT tables - Profiles: {self.archetype_profiles_table}")
        if self.endpoint_url:
            logger.info(f"Using local DynamoDB endpoint: {self.endpoint_url}")

    def _get_dynamodb_kwargs(self) -> Dict[str, Any]:
        """Get DynamoDB connection parameters (local or AWS)."""
        kwargs: Dict[str, Any] = {"region_name": self.region}

        if self.endpoint_url:
            # Local DynamoDB configuration
            kwargs.update(
                {
                    "endpoint_url": self.endpoint_url,
                    "aws_access_key_id": "dummy",
                    "aws_secret_access_key": "dummy",
                }
            )

        # Reuse connections aggressively and let aiobotocore handle
        # transient failures (adaptive retries back off on throttling).
        kwargs["config"] = Config(
            max_pool_connections=50,
            retries={"max_attempts": 5, "mode": "adaptive"},
        )

        return kwargs

    async def _get_resource(self) -> Any:
        """Return the long-lived aioboto3 DynamoDB resource, creating it on
        first use.

        Uses a double-checked lock so concurrent callers during cold-start
        only pay the construction cost once. The resource is held alive via
        an :class:`AsyncExitStack` that is closed in :meth:`close` (called
        in tests; Lambda relies on container teardown).
        """
        if self._resource is not None:
            return self._resource
        async with self._init_lock:
            if self._resource is not None:
                return self._resource
            stack = AsyncExitStack()
            try:
                resource = await stack.enter_async_context(
                    self.session.resource("dynamodb", **self._get_dynamodb_kwargs())
                )
            except Exception:
                # Ensure we don't leak the partially-entered stack on failure
                await stack.aclose()
                raise
            self._exit_stack = stack
            self._resource = resource
            return self._resource

    async def close(self) -> None:
        """Tear down the long-lived resource. Safe to call multiple times.

        Primarily used by tests; the Lambda runtime will clean up the
        container on shutdown.
        """
        stack = self._exit_stack
        self._exit_stack = None
        self._resource = None
        if stack is not None:
            await stack.aclose()

    async def get_user_profile(self, user_id: str) -> Optional[UserProfile]:
        """
        Get user profile by user ID

        Args:
            user_id: Cognito sub (UUID)

        Returns:
            UserProfile if found, None otherwise
        """
        try:
            dynamodb = await self._get_resource()
            table = await dynamodb.Table(self.users_table)

            response = await table.get_item(Key={"user_id": user_id})

            if "Item" in response:
                item = response["Item"]
                # email is required but may be absent for profiles created
                # before the field was enforced — default to empty string
                # so the caller can repair it with Cognito data
                item.setdefault("email", "")
                return UserProfile.from_dynamodb_item(item)
            return None

        except ClientError as e:
            logger.error(f"DynamoDB error getting user profile {user_id}: {e}")
            raise InternalServerError(f"Failed to get user profile: {str(e)}")
        except Exception as e:
            logger.error(f"Unexpected error getting user profile {user_id}: {e}")
            raise InternalServerError(f"Unexpected error: {str(e)}")

    async def create_user_profile(self, user_profile: UserProfile) -> UserProfile:
        """
        Create a new user profile

        Args:
            user_profile: UserProfile to create

        Returns:
            Created UserProfile
        """
        try:
            dynamodb = await self._get_resource()
            table = await dynamodb.Table(self.users_table)

            item = user_profile.to_dynamodb_item()

            # Use condition to prevent overwriting existing users
            await table.put_item(
                Item=item, ConditionExpression="attribute_not_exists(user_id)"
            )

            logger.info(f"Created user profile for {user_profile.user_id}")
            return user_profile

        except ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                logger.warning(f"User profile already exists: {user_profile.user_id}")
                # Return existing profile
                existing_profile = await self.get_user_profile(user_profile.user_id)
                if existing_profile is None:
                    raise InternalServerError(
                        f"User profile should exist but could not be retrieved: "
                        f"{user_profile.user_id}"
                    )
                return existing_profile
            else:
                logger.error(f"DynamoDB error creating user profile: {e}")
                raise InternalServerError(f"Failed to create user profile: {str(e)}")
        except Exception as e:
            logger.error(f"Unexpected error creating user profile: {e}")
            raise InternalServerError(f"Unexpected error: {str(e)}")

    async def update_user_profile(self, user_profile: UserProfile) -> UserProfile:
        """
        Update existing user profile

        Args:
            user_profile: UserProfile with updated data

        Returns:
            Updated UserProfile
        """
        try:
            # Update the timestamp
            user_profile.updated_at = (
                datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            )

            dynamodb = await self._get_resource()
            table = await dynamodb.Table(self.users_table)

            item = user_profile.to_dynamodb_item()

            await table.put_item(Item=item)

            logger.info(f"Updated user profile for {user_profile.user_id}")
            return user_profile

        except ClientError as e:
            logger.error(f"DynamoDB error updating user profile: {e}")
            raise InternalServerError(f"Failed to update user profile: {str(e)}")
        except Exception as e:
            logger.error(f"Unexpected error updating user profile: {e}")
            raise InternalServerError(f"Unexpected error: {str(e)}")

    async def delete_user_profile(self, user_id: str) -> bool:
        """
        Delete user profile (for account deletion)

        Args:
            user_id: Cognito sub (UUID)

        Returns:
            True if deleted successfully
        """
        try:
            dynamodb = await self._get_resource()
            table = await dynamodb.Table(self.users_table)

            await table.delete_item(Key={"user_id": user_id})

            logger.info(f"Deleted user profile for {user_id}")
            return True

        except ClientError as e:
            logger.error(f"DynamoDB error deleting user profile: {e}")
            raise InternalServerError(f"Failed to delete user profile: {str(e)}")
        except Exception as e:
            logger.error(f"Unexpected error deleting user profile: {e}")
            raise InternalServerError(f"Unexpected error: {str(e)}")

    async def sync_user_with_cognito(
        self, user_id: str, cognito_user_data: Dict[str, Any]
    ) -> UserProfile:
        """
        Sync user profile with latest Cognito data

        Args:
            user_id: Cognito sub (UUID)
            cognito_user_data: Data from Cognito GetUser/AdminGetUser

        Returns:
            Updated UserProfile
        """
        try:
            # Get existing profile or create new one
            existing_profile = await self.get_user_profile(user_id)

            if existing_profile:
                # Update existing profile with Cognito data
                existing_profile.update_from_cognito(cognito_user_data)
                return await self.update_user_profile(existing_profile)
            else:
                # Create new profile from Cognito data
                new_profile = UserProfile.from_cognito_user(cognito_user_data, user_id)
                return await self.create_user_profile(new_profile)

        except Exception as e:
            logger.error(f"Error syncing user with Cognito: {e}")
            raise InternalServerError(f"Failed to sync user with Cognito: {str(e)}")

    async def record_user_activity(self, user_id: str, activity_type: str) -> None:
        """
        Record user activity for analytics

        Args:
            user_id: Cognito sub (UUID)
            activity_type: Type of activity ('chat', 'login', etc.)
        """
        try:
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            current_time = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

            dynamodb = await self._get_resource()
            table = await dynamodb.Table(self.activity_table)

            # Use atomic updates to increment counters
            key = {"user_id": user_id, "activity_date": today}

            if activity_type == "chat":
                await table.update_item(
                    Key=key,
                    UpdateExpression=(
                        "ADD chat_messages :inc SET last_chat_at = :time"
                    ),
                    ExpressionAttributeValues={":inc": 1, ":time": current_time},
                )
            elif activity_type == "login":
                await table.update_item(
                    Key=key,
                    UpdateExpression=("ADD login_count :inc SET last_login_at = :time"),
                    ExpressionAttributeValues={":inc": 1, ":time": current_time},
                )

            # Also update the user profile's conversation count if it's a chat
            if activity_type == "chat":
                users_table = await dynamodb.Table(self.users_table)
                await users_table.update_item(
                    Key={"user_id": user_id},
                    UpdateExpression=(
                        "ADD conversation_count :inc SET updated_at = :time"
                    ),
                    ExpressionAttributeValues={":inc": 1, ":time": current_time},
                )

        except ClientError as e:
            logger.error(f"DynamoDB error recording activity: {e}")
            # Don't raise error for activity tracking failures
        except Exception as e:
            logger.error(f"Unexpected error recording activity: {e}")

    async def get_user_by_email(self, email: str) -> Optional[UserProfile]:
        """
        Get user profile by email (using GSI)

        Args:
            email: User's email address

        Returns:
            UserProfile if found, None otherwise
        """
        try:
            # Normalize email to lowercase for case-insensitive matching
            normalized_email = email.lower().strip()

            dynamodb = await self._get_resource()
            table = await dynamodb.Table(self.users_table)

            # Query GSI on email
            response = await table.query(
                IndexName="email-index",
                KeyConditionExpression="email = :email",
                ExpressionAttributeValues={":email": normalized_email},
            )

            items = response.get("Items") or []
            if not items:
                return None
            if len(items) > 1:
                # Orphaned rows from deleted Cognito users look identical to
                # live ones here. Resolving silently is how an echo spent
                # months landing in an account nobody signs into.
                logger.warning(
                    f"Email {normalized_email} resolves to {len(items)} user "
                    "rows; choosing the most recently active"
                )
            ranked = _rank_profile_rows(items)
            return UserProfile.from_dynamodb_item(ranked[0])

        except ClientError as e:
            logger.error(f"DynamoDB error getting user by email: {e}")
            raise InternalServerError(f"Failed to get user by email: {str(e)}")
        except Exception as e:
            logger.error(f"Unexpected error getting user by email: {e}")
            raise InternalServerError(f"Unexpected error: {str(e)}")

    async def update_last_login(self, user_id: str) -> None:
        """
        Update user's last login timestamp

        Args:
            user_id: Cognito sub (UUID)
        """
        try:
            current_time = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

            dynamodb = await self._get_resource()
            table = await dynamodb.Table(self.users_table)

            await table.update_item(
                Key={"user_id": user_id},
                UpdateExpression="SET last_login_at = :time, updated_at = :time",
                ExpressionAttributeValues={":time": current_time},
            )

            # Also record login activity
            await self.record_user_activity(user_id, "login")

        except Exception as e:
            logger.error(f"Error updating last login: {e}")
            # Don't raise error for login timestamp failures

    # ========================================
    # CONVERSATION MANAGEMENT METHODS
    # ========================================

    async def create_conversation(self, conversation: Conversation) -> Conversation:
        """
        Create a new conversation in DynamoDB

        Args:
            conversation: Conversation object to create

        Returns:
            Conversation: The created conversation

        Raises:
            InternalServerError: If conversation creation fails
        """
        try:
            dynamodb = await self._get_resource()
            table = await dynamodb.Table(self.conversations_table)

            # Convert to DynamoDB item
            item = conversation.to_dynamodb_item()

            await table.put_item(
                Item=item,
                ConditionExpression="attribute_not_exists(conversation_id)",
            )

            logger.info(
                f"Created conversation {conversation.conversation_id} "
                f"for user {conversation.user_id}"
            )
            return conversation

        except ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                logger.error(
                    f"Conversation {conversation.conversation_id} already exists"
                )
                raise InternalServerError("Conversation already exists")
            else:
                logger.error(f"DynamoDB error creating conversation: {e}")
                raise InternalServerError(f"Failed to create conversation: {str(e)}")
        except Exception as e:
            logger.error(f"Unexpected error creating conversation: {e}")
            raise InternalServerError(f"Unexpected error: {str(e)}")

    async def get_conversation(
        self, conversation_id: str, user_id: str
    ) -> Optional[Conversation]:
        """
        Get a conversation by ID and user ID

        Args:
            conversation_id: The conversation ID
            user_id: The user ID (for security)

        Returns:
            Optional[Conversation]: The conversation if found and belongs to user
        """
        try:
            dynamodb = await self._get_resource()
            table = await dynamodb.Table(self.conversations_table)

            response = await table.get_item(
                Key={"conversation_id": conversation_id, "user_id": user_id}
            )

            if "Item" in response:
                conversation = Conversation.from_dynamodb_item(response["Item"])
                # Security check: ensure conversation belongs to the requesting user
                if conversation.user_id == user_id:
                    return conversation
                else:
                    logger.warning(
                        f"User {user_id} attempted to access conversation "
                        f"{conversation_id} owned by {conversation.user_id}"
                    )
                    return None
            return None

        except ClientError as e:
            logger.error(f"DynamoDB error getting conversation: {e}")
            raise InternalServerError(f"Failed to get conversation: {str(e)}")
        except Exception as e:
            logger.error(f"Unexpected error getting conversation: {e}")
            raise InternalServerError(f"Unexpected error: {str(e)}")

    async def update_conversation(self, conversation: Conversation) -> Conversation:
        """
        Update an existing conversation

        Args:
            conversation: Updated conversation object

        Returns:
            Conversation: The updated conversation
        """
        try:
            dynamodb = await self._get_resource()
            table = await dynamodb.Table(self.conversations_table)

            # Update only specific fields to avoid overwriting
            update_expression = (
                "SET #title = :title, updated_at = :updated_at, "
                "message_count = :message_count, total_tokens = :total_tokens, "
                "last_message_at = :last_message_at"
            )
            expression_attribute_names = {"#title": "title"}
            expression_attribute_values = {
                ":title": conversation.title,
                ":updated_at": conversation.updated_at,
                ":message_count": conversation.message_count,
                ":total_tokens": conversation.total_tokens,
                ":last_message_at": conversation.last_message_at,
            }

            await table.update_item(
                Key={
                    "conversation_id": conversation.conversation_id,
                    "user_id": conversation.user_id,
                },
                UpdateExpression=update_expression,
                ExpressionAttributeNames=expression_attribute_names,
                ExpressionAttributeValues=expression_attribute_values,
            )

            return conversation

        except ClientError as e:
            logger.error(f"DynamoDB error updating conversation: {e}")
            raise InternalServerError(f"Failed to update conversation: {str(e)}")
        except Exception as e:
            logger.error(f"Unexpected error updating conversation: {e}")
            raise InternalServerError(f"Unexpected error: {str(e)}")

    async def increment_conversation_activity(
        self,
        conversation_id: str,
        user_id: str,
        *,
        message_delta: int = 1,
        token_delta: int = 0,
        title: Optional[str] = None,
    ) -> None:
        """Atomically bump a conversation's activity counters.

        Uses DynamoDB ``ADD`` for ``message_count``/``total_tokens`` so the
        concurrent user- and assistant-message writes in the chat path each
        apply their own increment. The previous ``SET message_count = :v``
        (read-modify-write against an in-memory value) let two concurrent
        turns both read N and both write N+1, silently dropping one — which
        starved the summary threshold and made cross-session recall
        inconsistent.

        Timestamps are SET to now. ``title`` is written with
        ``if_not_exists`` so the first message's title is never clobbered by
        a later concurrent write (and is a no-op when a title already exists,
        as it does for MirrorGPT conversations created with a title).

        One round-trip, same cost as the old SET — correctness win, no added
        latency.
        """
        try:
            dynamodb = await self._get_resource()
            table = await dynamodb.Table(self.conversations_table)

            now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            set_parts = [
                "updated_at = :updated_at",
                "last_message_at = :last_message_at",
            ]
            expression_attribute_names: Dict[str, str] = {}
            expression_attribute_values: Dict[str, Any] = {
                ":updated_at": now,
                ":last_message_at": now,
                ":mc": message_delta,
                ":tk": token_delta,
            }
            if title:
                set_parts.append("#title = if_not_exists(#title, :title)")
                expression_attribute_names["#title"] = "title"
                expression_attribute_values[":title"] = title

            update_expression = (
                "SET "
                + ", ".join(set_parts)
                + " ADD message_count :mc, total_tokens :tk"
            )

            kwargs: Dict[str, Any] = {
                "Key": {
                    "conversation_id": conversation_id,
                    "user_id": user_id,
                },
                "UpdateExpression": update_expression,
                "ExpressionAttributeValues": expression_attribute_values,
            }
            if expression_attribute_names:
                kwargs["ExpressionAttributeNames"] = expression_attribute_names

            await table.update_item(**kwargs)

        except ClientError as e:
            logger.error(f"DynamoDB error incrementing conversation activity: {e}")
            raise InternalServerError(
                f"Failed to increment conversation activity: {str(e)}"
            )
        except Exception as e:
            logger.error(f"Unexpected error incrementing conversation activity: {e}")
            raise InternalServerError(f"Unexpected error: {str(e)}")

    async def update_conversation_summary(
        self, conversation: Conversation
    ) -> Conversation:
        """Update only the continuity-memory fields on a conversation.

        Kept separate from update_conversation() so summary writes never
        race with message_count / last_message_at updates from the chat
        path. See docs/MIRRORGPT_CONTINUITY_MEMORY.md.
        """
        try:
            dynamodb = await self._get_resource()
            table = await dynamodb.Table(self.conversations_table)

            await table.update_item(
                Key={
                    "conversation_id": conversation.conversation_id,
                    "user_id": conversation.user_id,
                },
                UpdateExpression=(
                    "SET summary = :summary, "
                    "key_themes = :key_themes, "
                    "open_threads = :open_threads, "
                    "nudge_eligible = :nudge_eligible, "
                    "nudge_reason = :nudge_reason, "
                    "summarized_through_message_id = :stmid, "
                    "summarized_at = :sat"
                ),
                ExpressionAttributeValues={
                    ":summary": conversation.summary,
                    ":key_themes": key_themes_to_items(conversation.key_themes),
                    ":open_threads": conversation.open_threads or [],
                    ":nudge_eligible": conversation.nudge_eligible,
                    ":nudge_reason": conversation.nudge_reason or "",
                    ":stmid": conversation.summarized_through_message_id,
                    ":sat": conversation.summarized_at,
                },
            )

            return conversation

        except ClientError as e:
            logger.error(f"DynamoDB error updating conversation summary: {e}")
            raise InternalServerError(
                f"Failed to update conversation summary: {str(e)}"
            )
        except Exception as e:
            logger.error(f"Unexpected error updating conversation summary: {e}")
            raise InternalServerError(f"Unexpected error: {str(e)}")

    async def get_user_conversations(
        self, user_id: str, limit: int = 50, include_archived: bool = False
    ) -> List[Conversation]:
        """
        Get all conversations for a user, sorted by last activity

        Args:
            user_id: The user ID
            limit: Maximum number of conversations to return
            include_archived: Whether to include archived conversations

        Returns:
            List[Conversation]: User's conversations
        """
        try:
            dynamodb = await self._get_resource()
            table = await dynamodb.Table(self.conversations_table)

            # Query using GSI (user_id + last_message_at)
            response = await table.query(
                IndexName="user-conversations-index",
                KeyConditionExpression="user_id = :user_id",
                ExpressionAttributeValues={":user_id": user_id},
                ScanIndexForward=False,  # Sort by last_message_at descending
                Limit=limit,
            )

            conversations = []
            for item in response.get("Items", []):
                conversation = Conversation.from_dynamodb_item(item)

                # Filter archived conversations if not requested
                if not include_archived and conversation.is_archived:
                    continue

                conversations.append(conversation)

            return conversations

        except ClientError as e:
            logger.error(f"DynamoDB error getting user conversations: {e}")
            raise InternalServerError(f"Failed to get user conversations: {str(e)}")
        except Exception as e:
            logger.error(f"Unexpected error getting user conversations: {e}")
            raise InternalServerError(f"Unexpected error: {str(e)}")

    async def archive_conversation(self, conversation_id: str, user_id: str) -> bool:
        """
        Archive a conversation (soft delete)

        Args:
            conversation_id: The conversation ID
            user_id: The user ID (for security validation)

        Returns:
            bool: True if archived successfully
        """
        try:
            dynamodb = await self._get_resource()
            table = await dynamodb.Table(self.conversations_table)

            # First verify the conversation belongs to the user
            response = await table.get_item(
                Key={"conversation_id": conversation_id, "user_id": user_id}
            )
            if "Item" not in response:
                return False

            update_expr = "SET is_archived = :archived, updated_at = :updated_at"
            await table.update_item(
                Key={"conversation_id": conversation_id, "user_id": user_id},
                UpdateExpression=update_expr,
                ExpressionAttributeValues={
                    ":archived": True,
                    ":updated_at": datetime.now(timezone.utc)
                    .isoformat()
                    .replace("+00:00", "Z"),
                },
            )

            logger.info(f"Archived conversation {conversation_id} for user {user_id}")
            return True

        except ClientError as e:
            logger.error(f"DynamoDB error archiving conversation: {e}")
            return False
        except Exception as e:
            logger.error(f"Unexpected error archiving conversation: {e}")
            return False

    async def delete_conversation(self, conversation_id: str, user_id: str) -> bool:
        """
        Delete a conversation and all its messages (hard delete)

        Args:
            conversation_id: The conversation ID
            user_id: The user ID

        Returns:
            bool: True if deleted successfully
        """
        try:
            dynamodb = await self._get_resource()
            conversations_table = await dynamodb.Table(self.conversations_table)

            # Ownership first: nothing is deleted for a conversation that is
            # not this user's (the batch-delete grant on messages makes a
            # missed check here a cross-user delete).
            conversation_response = await conversations_table.get_item(
                Key={"conversation_id": conversation_id, "user_id": user_id}
            )
            if "Item" not in conversation_response:
                return False

            # Every page of messages: a query returns at most 1 MB, so a long
            # conversation left the rest behind. aioboto3's batch_writer is an
            # ASYNC context manager; `with` (not `async with`) skipped the
            # flush on exit and never wrote the deletes.
            messages_table = await dynamodb.Table(self.messages_table)
            query: Dict[str, Any] = {
                "KeyConditionExpression": "conversation_id = :conversation_id",
                "ExpressionAttributeValues": {":conversation_id": conversation_id},
                "ProjectionExpression": "conversation_id, #ts",
                "ExpressionAttributeNames": {"#ts": "timestamp"},
            }
            async with messages_table.batch_writer() as batch:
                while True:
                    response = await messages_table.query(**query)
                    for item in response.get("Items") or []:
                        await batch.delete_item(
                            Key={
                                "conversation_id": item["conversation_id"],
                                "timestamp": item["timestamp"],
                            }
                        )
                    last = response.get("LastEvaluatedKey")
                    if not last:
                        break
                    query["ExclusiveStartKey"] = last

            await conversations_table.delete_item(
                Key={"conversation_id": conversation_id, "user_id": user_id}
            )

            logger.info(
                f"Deleted conversation {conversation_id} and its messages "
                f"for user {user_id}"
            )
            return True

        except ClientError as e:
            logger.error(f"DynamoDB error deleting conversation: {e}")
            return False
        except Exception as e:
            logger.error(f"Unexpected error deleting conversation: {e}")
            return False

    # ========================================
    # MESSAGE MANAGEMENT METHODS
    # ========================================

    async def create_message(self, message: ConversationMessage) -> ConversationMessage:
        """
        Create a new message in a conversation

        Args:
            message: ConversationMessage object to create

        Returns:
            ConversationMessage: The created message
        """
        try:
            dynamodb = await self._get_resource()
            table = await dynamodb.Table(self.messages_table)

            # Convert to DynamoDB item
            item = message.to_dynamodb_item()

            await table.put_item(Item=item)

            logger.debug(
                f"Created message {message.message_id} in conversation "
                f"{message.conversation_id}"
            )
            return message

        except ClientError as e:
            logger.error(f"DynamoDB error creating message: {e}")
            raise InternalServerError(f"Failed to create message: {str(e)}")
        except Exception as e:
            logger.error(f"Unexpected error creating message: {e}")
            raise InternalServerError(f"Unexpected error: {str(e)}")

    async def get_conversation_messages(
        self,
        conversation_id: str,
        limit: Optional[int] = None,
        last_evaluated_key: Optional[Dict] = None,
    ) -> tuple[List[ConversationMessage], Optional[Dict]]:
        """
        Get messages for a conversation with pagination

        Args:
            conversation_id: The conversation ID
            limit: Maximum number of messages to return
            last_evaluated_key: Pagination key from previous request

        Returns:
            tuple: (messages, next_pagination_key)
        """
        try:
            dynamodb = await self._get_resource()
            table = await dynamodb.Table(self.messages_table)

            query_kwargs = {
                "KeyConditionExpression": "conversation_id = :conversation_id",
                "ExpressionAttributeValues": {":conversation_id": conversation_id},
                "ScanIndexForward": True,  # Sort by timestamp ascending
            }

            if limit:
                query_kwargs["Limit"] = limit

            if last_evaluated_key:
                query_kwargs["ExclusiveStartKey"] = last_evaluated_key

            response = await table.query(**query_kwargs)

            messages = []
            for item in response.get("Items", []):
                messages.append(ConversationMessage.from_dynamodb_item(item))

            # Return pagination key if there are more items
            next_key = response.get("LastEvaluatedKey")

            return messages, next_key

        except ClientError as e:
            logger.error(f"DynamoDB error getting messages: {e}")
            raise InternalServerError(f"Failed to get messages: {str(e)}")
        except Exception as e:
            logger.error(f"Unexpected error getting messages: {e}")
            raise InternalServerError(f"Unexpected error: {str(e)}")

    async def get_recent_messages(
        self, conversation_id: str, limit: int = 20
    ) -> List[ConversationMessage]:
        """
        Get the most recent messages for a conversation

        Args:
            conversation_id: The conversation ID
            limit: Number of recent messages to return

        Returns:
            List[ConversationMessage]: Recent messages in chronological order
        """
        try:
            dynamodb = await self._get_resource()
            table = await dynamodb.Table(self.messages_table)

            response = await table.query(
                KeyConditionExpression="conversation_id = :conversation_id",
                ExpressionAttributeValues={":conversation_id": conversation_id},
                ScanIndexForward=False,  # Get newest first
                Limit=limit,
            )

            messages = []
            for item in response.get("Items", []):
                messages.append(ConversationMessage.from_dynamodb_item(item))

            # Reverse to get chronological order (oldest first)
            messages.reverse()
            return messages

        except ClientError as e:
            logger.error(f"DynamoDB error getting recent messages: {e}")
            raise InternalServerError(f"Failed to get recent messages: {str(e)}")
        except Exception as e:
            logger.error(f"Unexpected error getting recent messages: {e}")
            raise InternalServerError(f"Unexpected error: {str(e)}")

    # ========================================
    # MIRRORGPT ARCHETYPE PROFILE METHODS
    # ========================================

    async def get_quiz_questions(self) -> List[Dict[str, Any]]:
        """Get all active quiz questions from DynamoDB.

        Quiz questions are static configuration that changes only at deploy
        time, but historically this method ran a full `table.scan()` on every
        request that touched the quiz flow. We cache the scan result in-process
        with a TTL (default 5 minutes, override via
        ``QUIZ_QUESTIONS_CACHE_TTL_SECONDS``).

        Returns:
            List of question objects (the items DynamoDB returns; empty list
            on error, mirroring previous behavior).
        """
        global _QUIZ_CACHE

        # Fast path: serve from cache without taking the lock.
        cached = _QUIZ_CACHE
        if cached is not None:
            expiry, data = cached
            if time.monotonic() < expiry:
                return data

        # Slow path: serialize re-population so a stampede of concurrent
        # callers (e.g. a burst of quiz starts) collapses to a single scan.
        async with _get_quiz_cache_lock():
            cached = _QUIZ_CACHE
            if cached is not None:
                expiry, data = cached
                if time.monotonic() < expiry:
                    return data
            try:
                dynamodb = await self._get_resource()
                table = await dynamodb.Table(self.quiz_questions_table)
                response = await table.scan()
                questions = response.get("Items", [])
            except Exception as e:
                logger.error(f"Error getting quiz questions: {e}")
                # Don't cache failures — return empty list so a transient
                # DDB error doesn't poison the cache for 5 minutes.
                return []
            _QUIZ_CACHE = (time.monotonic() + _QUIZ_CACHE_TTL, questions)
            return questions

    # ========================================
    # PUSH NOTIFICATION DEVICE TOKEN METHODS
    # ========================================

    async def save_device_token(
        self, user_id: str, device_token: str, endpoint_arn: str, platform: str
    ) -> bool:
        """
        Save or update a device token for a user

        Args:
            user_id: Cognito sub (UUID)
            device_token: FCM/APNs token
            endpoint_arn: SNS platform endpoint ARN
            platform: 'android' or 'ios'

        Returns:
            bool: True if saved successfully
        """
        try:
            from ..models.device_token import DeviceToken

            token_obj = DeviceToken(
                user_id=user_id,
                device_token=device_token,
                endpoint_arn=endpoint_arn,
                platform=platform,
            )

            dynamodb = await self._get_resource()
            table = await dynamodb.Table(self.device_tokens_table)
            await table.put_item(Item=token_obj.to_dynamodb_item())

            logger.info(
                f"Saved device token for user {user_id} on {platform}. "
                f"Endpoint: {endpoint_arn}"
            )
            return True
        except Exception as e:
            logger.error(f"Error saving device token for user {user_id}: {e}")
            return False

    async def get_user_device_tokens(self, user_id: str) -> List[Dict[str, Any]]:
        """
        Get all registered device tokens for a user

        Args:
            user_id: Cognito sub (UUID)

        Returns:
            List of device token records
        """
        try:
            dynamodb = await self._get_resource()
            table = await dynamodb.Table(self.device_tokens_table)
            response = await table.query(
                KeyConditionExpression="user_id = :user_id",
                ExpressionAttributeValues={":user_id": user_id},
            )
            return response.get("Items", [])
        except Exception as e:
            logger.error(f"Error getting device tokens for user {user_id}: {e}")
            return []

    async def scan_active_device_user_ids(self) -> List[str]:
        """Distinct, non-GUEST user_ids that have at least one active device
        token — i.e. everyone who can receive a push. Used by the hourly Soul
        Ping dispatch job to enumerate candidates.

        Runs a paginated scan with a projection (user_id + is_active only) to
        keep it cheap; at current scale this is acceptable for an hourly job.
        """
        user_ids: set[str] = set()
        try:
            dynamodb = await self._get_resource()
            table = await dynamodb.Table(self.device_tokens_table)
            scan_kwargs: Dict[str, Any] = {
                "ProjectionExpression": "user_id, is_active",
            }
            while True:
                response = await table.scan(**scan_kwargs)
                for item in response.get("Items", []):
                    uid = item.get("user_id")
                    if uid and uid != "GUEST" and item.get("is_active", True):
                        user_ids.add(uid)
                last_key = response.get("LastEvaluatedKey")
                if not last_key:
                    break
                scan_kwargs["ExclusiveStartKey"] = last_key
        except Exception as e:
            logger.error(f"Error scanning active device user_ids: {e}")
        return list(user_ids)

    async def scan_items(
        self,
        table_name: str,
        filter_expression: Optional[str] = None,
        expression_values: Optional[Dict[str, Any]] = None,
        expression_names: Optional[Dict[str, str]] = None,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Generic paginated scan. Returns all matching items (following
        LastEvaluatedKey), or up to ``limit`` when given.

        A full-table scan — use only for low-frequency batch jobs (e.g. the
        daily reconciliation cron), never on a request path. Returns [] on
        error so a transient DDB failure can't crash the caller.
        """
        try:
            dynamodb = await self._get_resource()
            table = await dynamodb.Table(table_name)
            scan_kwargs: Dict[str, Any] = {}
            if filter_expression:
                scan_kwargs["FilterExpression"] = filter_expression
            if expression_values:
                scan_kwargs["ExpressionAttributeValues"] = expression_values
            if expression_names:
                scan_kwargs["ExpressionAttributeNames"] = expression_names

            items: List[Dict[str, Any]] = []
            while True:
                response = await table.scan(**scan_kwargs)
                items.extend(response.get("Items", []))
                if limit is not None and len(items) >= limit:
                    return items[:limit]
                last_key = response.get("LastEvaluatedKey")
                if not last_key:
                    break
                scan_kwargs["ExclusiveStartKey"] = last_key
            return items
        except Exception as e:
            logger.error(f"Error scanning {table_name}: {e}")
            return []

    async def save_soul_ping(self, ping: "SoulPing") -> bool:
        """Persist a sent Soul Ping (source of truth for the one-per-hour
        throttle + future in-app feed)."""
        try:
            dynamodb = await self._get_resource()
            table = await dynamodb.Table(self.soul_pings_table)
            await table.put_item(Item=ping.to_dynamodb_item())
            return True
        except Exception as e:
            logger.error(f"Error saving soul ping for user {ping.user_id}: {e}")
            return False

    async def get_last_soul_ping(self, user_id: str) -> Optional["SoulPing"]:
        """Most recent Soul Ping for a user (PK user_id, SK sent_at desc)."""
        try:
            dynamodb = await self._get_resource()
            table = await dynamodb.Table(self.soul_pings_table)
            response = await table.query(
                KeyConditionExpression="user_id = :uid",
                ExpressionAttributeValues={":uid": user_id},
                ScanIndexForward=False,  # newest first
                Limit=1,
            )
            items = response.get("Items", [])
            return SoulPing.from_dynamodb_item(items[0]) if items else None
        except Exception as e:
            logger.error(f"Error getting last soul ping for user {user_id}: {e}")
            return None

    async def mark_soul_ping_read(self, user_id: str, ping_id: str) -> bool:
        """Set ``read_at=now`` on the user's ping with this ``ping_id``.

        Returns True if a matching row was found (idempotent — already-read
        rows return True without a rewrite). ``ping_id`` isn't a table key, so
        we page the user's recent rows (newest first) to resolve its ``sent_at``
        key, then update by key.
        """
        try:
            dynamodb = await self._get_resource()
            table = await dynamodb.Table(self.soul_pings_table)
            response = await table.query(
                KeyConditionExpression="user_id = :uid",
                ExpressionAttributeValues={":uid": user_id},
                ScanIndexForward=False,  # newest first
                Limit=50,
            )
            target = next(
                (
                    item
                    for item in response.get("Items", [])
                    if item.get("ping_id") == ping_id
                ),
                None,
            )
            if not target:
                return False
            if target.get("read_at"):
                return True  # already marked — idempotent
            now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            await table.update_item(
                Key={"user_id": user_id, "sent_at": target["sent_at"]},
                UpdateExpression="SET read_at = :r",
                ExpressionAttributeValues={":r": now},
            )
            return True
        except Exception as e:
            logger.error(f"Error marking soul ping read for user {user_id}: {e}")
            return False

    async def get_device_token(
        self, user_id: str, device_token: str
    ) -> Optional[Dict[str, Any]]:
        """
        Get a specific device token record

        Args:
            user_id: Cognito sub (UUID)
            device_token: The FCM/APNs token

        Returns:
            Device token record if found
        """
        try:
            dynamodb = await self._get_resource()
            table = await dynamodb.Table(self.device_tokens_table)
            response = await table.get_item(
                Key={"user_id": user_id, "device_token": device_token}
            )
            return response.get("Item")
        except Exception as e:
            logger.error(
                f"Error getting device token {device_token} for user {user_id}: {e}"
            )
            return None

    async def deidentify_device_token(self, user_id: str, device_token: str) -> bool:
        """
        Move a device token from a specific user to 'GUEST' status.
        This provides privacy for the user while maintaining the SNS endpoint
        for broadcast/retention notifications.

        Args:
            user_id: The ID of the user logging out
            device_token: The FCM/APNs token
        """
        try:
            # 1. Get existing registration
            reg = await self.get_device_token(user_id, device_token)
            if not reg:
                logger.info(f"No registration found to de-identify for user {user_id}")
                return True

            # 2. Create the GUEST record
            from ..models.device_token import DeviceToken

            guest_token = DeviceToken(
                user_id="GUEST",
                device_token=device_token,
                endpoint_arn=reg["endpoint_arn"],
                platform=reg["platform"],
            )

            dynamodb = await self._get_resource()
            table = await dynamodb.Table(self.device_tokens_table)

            # Save as GUEST
            await table.put_item(Item=guest_token.to_dynamodb_item())

            # Delete the user-specific record
            await table.delete_item(
                Key={"user_id": user_id, "device_token": device_token}
            )

            logger.info(
                f"De-identified device {device_token} for user {user_id} "
                f"(moved to GUEST)"
            )
            return True
        except Exception as e:
            logger.error(f"Error de-identifying device token for user {user_id}: {e}")
            return False

    async def delete_device_token(self, user_id: str, device_token: str) -> bool:
        """
        Hard delete a device token record (e.g., on token invalidation)
        """
        try:
            dynamodb = await self._get_resource()
            table = await dynamodb.Table(self.device_tokens_table)
            await table.delete_item(
                Key={"user_id": user_id, "device_token": device_token}
            )
            logger.info(f"Deleted device token {device_token} for user {user_id}")
            return True
        except Exception as e:
            logger.error(
                f"Error deleting device token {device_token} for user {user_id}: {e}"
            )
            return False

    async def cleanup_guest_registration(self, device_token: str) -> None:
        """
        Remove any 'GUEST' registration for this device token.
        Called when a real user registers the device.
        """
        try:
            dynamodb = await self._get_resource()
            table = await dynamodb.Table(self.device_tokens_table)
            await table.delete_item(
                Key={"user_id": "GUEST", "device_token": device_token}
            )
            logger.info(f"Cleaned up guest registration for device {device_token}")
        except Exception as e:
            logger.debug(f"Guest cleanup failed (likely didn't exist): {e}")

    async def get_user_archetype_profile(
        self, user_id: str
    ) -> Optional[Dict[str, Any]]:
        """
        Get user's archetype profile

        Args:
            user_id: User ID

        Returns:
            Dict containing archetype profile data or None
        """
        try:
            dynamodb = await self._get_resource()
            table = await dynamodb.Table(self.archetype_profiles_table)

            response = await table.get_item(Key={"user_id": user_id})

            if "Item" in response:
                return dict(response["Item"])
            return None

        except ClientError as e:
            logger.error(f"DynamoDB error getting archetype profile: {e}")
            raise InternalServerError(f"Failed to get archetype profile: {str(e)}")
        except Exception as e:
            logger.error(f"Unexpected error getting archetype profile: {e}")
            raise InternalServerError(f"Unexpected error: {str(e)}")

    async def save_user_archetype_profile(
        self, profile_data: Dict[str, Any]
    ) -> Dict[str, Any]:
        """
        Save user's archetype profile

        Args:
            profile_data: Complete profile data dictionary

        Returns:
            The saved profile data
        """
        try:
            dynamodb = await self._get_resource()
            table = await dynamodb.Table(self.archetype_profiles_table)

            await table.put_item(Item=profile_data)

            logger.info(
                f"Saved archetype profile for user {profile_data.get('user_id')}"
            )
            return profile_data

        except ClientError as e:
            logger.error(f"DynamoDB error saving archetype profile: {e}")
            raise InternalServerError(f"Failed to save archetype profile: {str(e)}")
        except Exception as e:
            logger.error(f"Unexpected error saving archetype profile: {e}")
            raise InternalServerError(f"Unexpected error: {str(e)}")

    # ========================================
    # MIRROR MOMENTS METHODS
    # ========================================

    async def save_mirror_moment(self, moment_data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Save Mirror Moment

        Args:
            moment_data: Mirror moment data

        Returns:
            The saved moment data
        """
        try:
            dynamodb = await self._get_resource()
            table = await dynamodb.Table(self.mirror_moments_table)

            await table.put_item(Item=moment_data)

            logger.info(
                f"Saved mirror moment {moment_data.get('moment_id')} "
                f"for user {moment_data.get('user_id')}"
            )
            return moment_data

        except ClientError as e:
            logger.error(f"DynamoDB error saving mirror moment: {e}")
            raise InternalServerError(f"Failed to save mirror moment: {str(e)}")
        except Exception as e:
            logger.error(f"Unexpected error saving mirror moment: {e}")
            raise InternalServerError(f"Unexpected error: {str(e)}")

    async def get_user_mirror_moments(
        self, user_id: str, limit: int = 10, acknowledged_only: bool = False
    ) -> List[Dict[str, Any]]:
        """
        Get user's Mirror Moments

        Args:
            user_id: User ID
            limit: Maximum number of moments
            acknowledged_only: Filter for acknowledged moments only

        Returns:
            List of mirror moments
        """
        try:
            dynamodb = await self._get_resource()
            table = await dynamodb.Table(self.mirror_moments_table)

            query_kwargs: Dict[str, Any] = {
                "KeyConditionExpression": "user_id = :user_id",
                "ExpressionAttributeValues": {":user_id": user_id},
                "ScanIndexForward": False,  # Most recent first
                "Limit": limit,
            }

            if acknowledged_only:
                query_kwargs["FilterExpression"] = "acknowledged = :ack"
                if "ExpressionAttributeValues" not in query_kwargs:
                    query_kwargs["ExpressionAttributeValues"] = {}
                query_kwargs["ExpressionAttributeValues"][":ack"] = True

            response = await table.query(**query_kwargs)

            return [dict(item) for item in response.get("Items", [])]

        except ClientError as e:
            logger.error(f"DynamoDB error getting mirror moments: {e}")
            raise InternalServerError(f"Failed to get mirror moments: {str(e)}")
        except Exception as e:
            logger.error(f"Unexpected error getting mirror moments: {e}")
            raise InternalServerError(f"Unexpected error: {str(e)}")

    async def acknowledge_mirror_moment(self, user_id: str, moment_id: str) -> bool:
        """
        Acknowledge a Mirror Moment

        Args:
            user_id: User ID
            moment_id: Moment ID to acknowledge

        Returns:
            True if successful
        """
        try:
            dynamodb = await self._get_resource()
            table = await dynamodb.Table(self.mirror_moments_table)

            current_time = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

            update_expr = "SET acknowledged = :ack, acknowledged_at = :timestamp"
            await table.update_item(
                Key={"user_id": user_id, "moment_id": moment_id},
                UpdateExpression=update_expr,
                ExpressionAttributeValues={
                    ":ack": True,
                    ":timestamp": current_time,
                },
            )

            logger.info(f"Acknowledged mirror moment {moment_id} for user {user_id}")
            return True

        except ClientError as e:
            logger.error(f"DynamoDB error acknowledging mirror moment: {e}")
            return False
        except Exception as e:
            logger.error(f"Unexpected error acknowledging mirror moment: {e}")
            return False

    # ========================================
    # PATTERN LOOPS METHODS
    # ========================================

    async def save_pattern_loop(self, loop_data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Save pattern loop data

        Args:
            loop_data: Pattern loop data

        Returns:
            The saved loop data
        """
        try:
            dynamodb = await self._get_resource()
            table = await dynamodb.Table(self.pattern_loops_table)

            await table.put_item(Item=loop_data)

            logger.debug(
                f"Saved pattern loop {loop_data.get('loop_id')} "
                f"for user {loop_data.get('user_id')}"
            )
            return loop_data

        except ClientError as e:
            logger.error(f"DynamoDB error saving pattern loop: {e}")
            raise InternalServerError(f"Failed to save pattern loop: {str(e)}")
        except Exception as e:
            logger.error(f"Unexpected error saving pattern loop: {e}")
            raise InternalServerError(f"Unexpected error: {str(e)}")

    async def get_user_pattern_loops(
        self, user_id: str, active_only: bool = True
    ) -> List[Dict[str, Any]]:
        """
        Get user's pattern loops

        Args:
            user_id: User ID
            active_only: Filter for active loops only

        Returns:
            List of pattern loops
        """
        try:
            dynamodb = await self._get_resource()
            table = await dynamodb.Table(self.pattern_loops_table)

            query_kwargs: Dict[str, Any] = {
                "KeyConditionExpression": "user_id = :user_id",
                "ExpressionAttributeValues": {":user_id": user_id},
                "ScanIndexForward": False,
            }

            if active_only:
                query_kwargs["FilterExpression"] = (
                    "#trend IN (:rising, :stable) AND #transformed <> :true"
                )
                query_kwargs["ExpressionAttributeNames"] = {
                    "#trend": "trend",
                    "#transformed": "transformation_detected",
                }
                if "ExpressionAttributeValues" not in query_kwargs:
                    query_kwargs["ExpressionAttributeValues"] = {}
                query_kwargs["ExpressionAttributeValues"].update(
                    {":rising": "rising", ":stable": "stable", ":true": True}
                )

            response = await table.query(**query_kwargs)

            return [dict(item) for item in response.get("Items", [])]

        except ClientError as e:
            logger.error(f"DynamoDB error getting pattern loops: {e}")
            raise InternalServerError(f"Failed to get pattern loops: {str(e)}")
        except Exception as e:
            logger.error(f"Unexpected error getting pattern loops: {e}")
            raise InternalServerError(f"Unexpected error: {str(e)}")

    async def update_pattern_loop(
        self, user_id: str, loop_id: str, updates: Dict[str, Any]
    ) -> bool:
        """
        Update a pattern loop

        Args:
            user_id: User ID
            loop_id: Loop ID
            updates: Dictionary of fields to update

        Returns:
            True if successful
        """
        try:
            dynamodb = await self._get_resource()
            table = await dynamodb.Table(self.pattern_loops_table)

            # Build update expression dynamically
            update_expressions = []
            expression_values = {}
            expression_names = {}

            for field, value in updates.items():
                if field in [
                    "trend",
                    "strength_score",
                    "transformation_detected",
                    "last_seen",
                    "occurrence_count",
                ]:
                    attr_name = f"#{field}"
                    attr_value = f":{field}"

                    update_expressions.append(f"{attr_name} = {attr_value}")
                    expression_names[attr_name] = field
                    expression_values[attr_value] = value

            if not update_expressions:
                return False

            update_expression = "SET " + ", ".join(update_expressions)

            await table.update_item(
                Key={"user_id": user_id, "loop_id": loop_id},
                UpdateExpression=update_expression,
                ExpressionAttributeNames=expression_names,
                ExpressionAttributeValues=expression_values,
            )

            logger.debug(f"Updated pattern loop {loop_id} for user {user_id}")
            return True

        except ClientError as e:
            logger.error(f"DynamoDB error updating pattern loop: {e}")
            return False
        except Exception as e:
            logger.error(f"Unexpected error updating pattern loop: {e}")
            return False

    # ========================================
    # HELPER METHODS FOR MIRRORGPT
    # ========================================

    async def get_item(
        self, table_name: str, key: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        """
        Generic get item method

        Args:
            table_name: DynamoDB table name
            key: Primary key for item

        Returns:
            Item data or None
        """
        try:
            dynamodb = await self._get_resource()
            table = await dynamodb.Table(table_name)

            response = await table.get_item(Key=key)

            if "Item" in response:
                return dict(response["Item"])
            return None

        except ClientError as e:
            logger.error(f"DynamoDB error getting item from {table_name}: {e}")
            raise InternalServerError(f"Failed to get item: {str(e)}")
        except Exception as e:
            logger.error(f"Unexpected error getting item from {table_name}: {e}")
            raise InternalServerError(f"Unexpected error: {str(e)}")

    async def put_item(self, table_name: str, item: Dict[str, Any]) -> Dict[str, Any]:
        """
        Generic put item method

        Args:
            table_name: DynamoDB table name
            item: Item data to store

        Returns:
            The stored item data
        """
        try:
            dynamodb = await self._get_resource()
            table = await dynamodb.Table(table_name)

            # DynamoDB rejects Python floats — convert to Decimal on write.
            await table.put_item(Item=_floats_to_decimal(item))

            return item

        except ClientError as e:
            logger.error(f"DynamoDB error putting item to {table_name}: {e}")
            raise InternalServerError(f"Failed to put item: {str(e)}")
        except Exception as e:
            logger.error(f"Unexpected error putting item to {table_name}: {e}")
            raise InternalServerError(f"Unexpected error: {str(e)}")

    async def query_items(
        self,
        table_name: str,
        key_condition: str,
        expression_values: Dict[str, Any],
        index_name: Optional[str] = None,
        limit: Optional[int] = None,
        scan_index_forward: bool = True,
        filter_expression: Optional[str] = None,
        expression_names: Optional[Dict[str, str]] = None,
    ) -> List[Dict[str, Any]]:
        """
        Generic query method for DynamoDB tables

        Args:
            table_name: DynamoDB table name
            key_condition: KeyConditionExpression
            expression_values: ExpressionAttributeValues
            index_name: Optional Global Secondary Index name
            limit: Limit number of items
            scan_index_forward: Sort order
            filter_expression: FilterExpression
            expression_names: ExpressionAttributeNames

        Returns:
            List of items
        """
        try:
            dynamodb = await self._get_resource()
            table = await dynamodb.Table(table_name)

            query_kwargs = {
                "KeyConditionExpression": key_condition,
                "ExpressionAttributeValues": expression_values,
                "ScanIndexForward": scan_index_forward,
            }

            if index_name:
                query_kwargs["IndexName"] = index_name

            if limit:
                query_kwargs["Limit"] = limit

            if filter_expression:
                query_kwargs["FilterExpression"] = filter_expression

            if expression_names:
                query_kwargs["ExpressionAttributeNames"] = expression_names

            response = await table.query(**query_kwargs)

            return [dict(item) for item in response.get("Items", [])]

        except ClientError as e:
            logger.error(f"DynamoDB error querying {table_name}: {e}")
            raise InternalServerError(f"Failed to query items: {str(e)}")
        except Exception as e:
            logger.error(f"Unexpected error querying {table_name}: {e}")
            raise InternalServerError(f"Unexpected error: {str(e)}")

    async def update_item(
        self,
        table_name: str,
        key: Dict[str, Any],
        update_expression: str,
        expression_values: Dict[str, Any],
        expression_names: Optional[Dict[str, str]] = None,
        condition_expression: Optional[str] = None,
    ) -> bool:
        """
        Generic update item method

        Args:
            table_name: DynamoDB table name
            key: Primary key for item
            update_expression: UpdateExpression
            expression_values: ExpressionAttributeValues
            expression_names: ExpressionAttributeNames
            condition_expression: Optional ConditionExpression. When the
                condition is not met the write is skipped and this returns
                False (NOT an error) — used for atomic, ordered writes.

        Returns:
            True if the write was applied; False if a condition_expression
            gate rejected it (or on error).
        """
        try:
            dynamodb = await self._get_resource()
            table = await dynamodb.Table(table_name)

            update_kwargs = {
                "Key": key,
                "UpdateExpression": update_expression,
                "ExpressionAttributeValues": expression_values,
            }

            if expression_names:
                update_kwargs["ExpressionAttributeNames"] = expression_names

            if condition_expression:
                update_kwargs["ConditionExpression"] = condition_expression

            await table.update_item(**update_kwargs)

            return True

        except ClientError as e:
            # A failed ConditionExpression is expected (ordered-write gate lost),
            # not an error — surface it as a benign False without noise.
            if (
                e.response.get("Error", {}).get("Code")
                == "ConditionalCheckFailedException"
            ):
                logger.info(
                    f"Conditional update skipped in {table_name} "
                    "(condition not met — stale/out-of-order write)"
                )
                return False
            logger.error(f"DynamoDB error updating item in {table_name}: {e}")
            return False
        except Exception as e:
            logger.error(f"Unexpected error updating item in {table_name}: {e}")
            return False

    async def get_user_quiz_results(self, user_id: str) -> List[Dict[str, Any]]:
        """
        Get all quiz results for a specific user

        Args:
            user_id: User ID (Cognito sub or anonymous ID)

        Returns:
            List of quiz results
        """
        try:
            dynamodb = await self._get_resource()
            table = await dynamodb.Table(self.quiz_results_table)

            # Query by user_id via the GSI provisioned in serverless.yml:
            # "user-quiz-index" (user_id HASH + completed_at RANGE). Order by
            # completed_at descending so the most recent result is first.
            response = await table.query(
                IndexName="user-quiz-index",
                KeyConditionExpression="user_id = :uid",
                ExpressionAttributeValues={":uid": user_id},
                ScanIndexForward=False,
            )

            return [dict(item) for item in response.get("Items", [])]

        except ClientError as e:
            logger.error(f"DynamoDB error getting quiz results for {user_id}: {e}")
            return []
        except Exception as e:
            logger.error(f"Unexpected error getting quiz results for {user_id}: {e}")
            return []

    async def save_quiz_results(self, quiz_data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Save archetype quiz results

        Args:
            quiz_data: Quiz results data including user_id and archetype

        Returns:
            Dict with success status and quiz_id
        """
        try:
            dynamodb = await self._get_resource()
            table = await dynamodb.Table(self.quiz_results_table)

            # Add quiz_id as partition key if not present. Build a new dict
            # rather than mutating the caller's — the project coding rule is
            # "ALWAYS create new objects, NEVER mutate existing ones."
            if "quiz_id" in quiz_data:
                item = quiz_data
            else:
                now_str = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
                item = {
                    **quiz_data,
                    "quiz_id": f"quiz_{quiz_data['user_id']}_{now_str}",
                }

            await table.put_item(Item=item)

            logger.info(f"Quiz results saved for user {item['user_id']}")

            return {
                "success": True,
                "quiz_id": item["quiz_id"],
                "user_id": item["user_id"],
            }

        except ClientError as e:
            logger.error(f"DynamoDB error saving quiz results: {e}")
            return {"success": False, "error": str(e)}
        except Exception as e:
            logger.error(f"Unexpected error saving quiz results: {e}")
            return {"success": False, "error": str(e)}

    async def delete_user_archetype_profile(self, user_id: str) -> bool:
        """
        Delete user archetype profile

        Args:
            user_id: User ID to delete

        Returns:
            True if deleted successfully
        """
        try:
            dynamodb = await self._get_resource()
            table = await dynamodb.Table(self.archetype_profiles_table)
            await table.delete_item(Key={"user_id": user_id})
            return True
        except Exception as e:
            logger.error(f"Error deleting archetype profile for {user_id}: {e}")
            return False

    # ========================================
    # SUBSCRIPTION & TRIAL MANAGEMENT METHODS
    # ========================================

    async def scan_users_with_trials(self) -> List[UserProfile]:
        """
        Scan all users with active trials for expiration checking

        Used by scheduled job to check trial expiration and send notifications

        Returns:
            List of UserProfile objects with active trials
        """
        try:
            dynamodb = await self._get_resource()
            table = await dynamodb.Table(self.users_table)

            # Scan for users with trial status
            response = await table.scan(
                FilterExpression="subscription_status = :trial",
                ExpressionAttributeValues={":trial": "trial"},
            )

            user_profiles = []
            for item in response.get("Items", []):
                user_profiles.append(UserProfile.from_dynamodb_item(item))

            # Handle pagination if there are more items
            while "LastEvaluatedKey" in response:
                response = await table.scan(
                    FilterExpression="subscription_status = :trial",
                    ExpressionAttributeValues={":trial": "trial"},
                    ExclusiveStartKey=response["LastEvaluatedKey"],
                )
                for item in response.get("Items", []):
                    user_profiles.append(UserProfile.from_dynamodb_item(item))

            logger.info(f"Found {len(user_profiles)} users with active trials")
            return user_profiles

        except ClientError as e:
            logger.error(f"DynamoDB error scanning users with trials: {e}")
            raise InternalServerError(f"Failed to scan users with trials: {str(e)}")
        except Exception as e:
            logger.error(f"Unexpected error scanning users with trials: {e}")
            raise InternalServerError(f"Unexpected error: {str(e)}")


@lru_cache(maxsize=1)
def get_dynamodb_service() -> "DynamoDBService":
    """Process-wide DynamoDBService singleton.

    DynamoDBService was being instantiated ~10 times across routers,
    controllers, and service classes — each construction sets up an
    aioboto3 session + table-resource cache. This factory hands out a
    single instance for the lifetime of the Lambda container.
    """
    return DynamoDBService()
