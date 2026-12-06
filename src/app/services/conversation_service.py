"""
Conversation service for managing chat history and context
Production-ready service with comprehensive error handling and optimization
OPTIMIZED: Added caching and parallel processing capabilities
"""

import logging
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional
from uuid import uuid4

from ..core.exceptions import InternalServerError, NotFoundError, ValidationError
from ..models.conversation import Conversation, ConversationMessage, ConversationSummary
from ..services.dynamodb_service import get_dynamodb_service
from ..services.openai_service import ChatMessage
from ..services.patterns.capture.erasure import erase_conversation_evidence

logger = logging.getLogger(__name__)


class ConversationService:
    """
    High-level service for managing persistent conversation history
    Handles business logic, validation, and optimization
    """

    def __init__(self):
        self.dynamodb_service = get_dynamodb_service()

        # Configuration for context management - read from environment variables
        self.max_context_messages = int(os.getenv("MAX_CONTEXT_MESSAGES", "30"))
        self.max_tokens_per_conversation = int(
            os.getenv("MAX_TOKENS_PER_CONVERSATION", "4000")
        )
        self.conversation_title_max_length = int(
            os.getenv("CONVERSATION_TITLE_MAX_LENGTH", "60")
        )

        # Feature flags
        self.enable_conversation_persistence = (
            os.getenv("ENABLE_CONVERSATION_PERSISTENCE", "true").lower() == "true"
        )
        self.enable_conversation_search = (
            os.getenv("ENABLE_CONVERSATION_SEARCH", "false").lower() == "true"
        )
        self.enable_message_encryption = (
            os.getenv("ENABLE_MESSAGE_ENCRYPTION", "false").lower() == "true"
        )

        # Performance settings
        self.conversation_cache_ttl = int(os.getenv("CONVERSATION_CACHE_TTL", "3600"))
        self.message_batch_size = int(os.getenv("MESSAGE_BATCH_SIZE", "25"))

        logger.info(
            f"ConversationService initialized - "
            f"Max context: {self.max_context_messages}, "
            f"Max tokens: {self.max_tokens_per_conversation}, "
            f"Title max length: {self.conversation_title_max_length}, "
            f"Persistence enabled: {self.enable_conversation_persistence}"
        )

    def is_persistence_enabled(self) -> bool:
        """Check if conversation persistence is enabled"""
        return self.enable_conversation_persistence

    def is_search_enabled(self) -> bool:
        """Check if conversation search is enabled"""
        return self.enable_conversation_search

    def is_encryption_enabled(self) -> bool:
        """Check if message encryption is enabled"""
        return self.enable_message_encryption

    async def create_conversation(
        self,
        user_id: str,
        title: Optional[str] = None,
        initial_message: Optional[str] = None,
    ) -> Conversation:
        """
        Create a new conversation for a user

        Args:
            user_id: The user ID
            title: Optional conversation title
            initial_message: Optional first message to generate title from

        Returns:
            Conversation: The created conversation

        Raises:
            ValidationError: If input validation fails
            InternalServerError: If creation fails
        """
        try:
            # Validate inputs
            if not user_id or not user_id.strip():
                raise ValidationError("User ID is required")

            # Generate title if not provided
            if not title and initial_message:
                title = self._generate_title_from_message(initial_message)
            elif not title:
                now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
                title = f"Conversation {now_str}"

            # Create conversation object
            conversation = Conversation(
                conversation_id=str(uuid4()),
                user_id=user_id.strip(),
                title=title[: self.conversation_title_max_length],
            )

            # Save to database
            created_conversation = await self.dynamodb_service.create_conversation(
                conversation
            )

            logger.info(
                f"Created conversation {created_conversation.conversation_id} "
                f"for user {user_id}"
            )
            return created_conversation

        except ValidationError:
            raise
        except Exception as e:
            logger.error(f"Error creating conversation for user {user_id}: {e}")
            raise InternalServerError(f"Failed to create conversation: {str(e)}")

    async def get_conversation(
        self, conversation_id: str, user_id: str
    ) -> Conversation:
        """
        Get a conversation by ID with user verification

        Args:
            conversation_id: The conversation ID
            user_id: The user ID (for security)

        Returns:
            Conversation: The conversation

        Raises:
            ValidationError: If inputs are invalid
            NotFoundError: If conversation not found
            InternalServerError: If retrieval fails
        """
        try:
            # Validate inputs
            if not conversation_id or not conversation_id.strip():
                raise ValidationError("Conversation ID is required")
            if not user_id or not user_id.strip():
                raise ValidationError("User ID is required")

            conversation = await self.dynamodb_service.get_conversation(
                conversation_id.strip(), user_id.strip()
            )

            if not conversation:
                raise NotFoundError(
                    f"Conversation {conversation_id} not found for user {user_id}"
                )

            return conversation

        except (ValidationError, NotFoundError):
            raise
        except Exception as e:
            logger.error(f"Error getting conversation {conversation_id}: {e}")
            raise InternalServerError(f"Failed to get conversation: {str(e)}")

    async def add_message_with_mirrorgpt_analysis(
        self,
        conversation_id: str,
        user_id: str,
        role: Literal["system", "user", "assistant"],
        content: str,
        token_count: Optional[int] = None,
        mirrorgpt_analysis: Optional[Dict[str, Any]] = None,
    ) -> ConversationMessage:
        """
        Add a message to a conversation with optional MirrorGPT analysis data

        Args:
            conversation_id: The conversation ID
            user_id: The user ID (for security)
            role: Message role ('user', 'assistant', 'system')
            content: Message content
            token_count: Optional token count for the message
            mirrorgpt_analysis: Optional MirrorGPT analysis data

        Returns:
            ConversationMessage: The created message with analysis

        Raises:
            ValidationError: If inputs are invalid
            NotFoundError: If conversation not found
            InternalServerError: If creation fails
        """
        try:
            # 1. Validate inputs
            self._validate_message_inputs(conversation_id, user_id, role, content)

            # 2. Verify conversation exists and belongs to user
            conversation = await self.get_conversation(conversation_id, user_id)

            # 3. Create message
            message = ConversationMessage(
                message_id=str(uuid4()),
                conversation_id=conversation_id.strip(),
                role=role,
                content=content.strip(),
                timestamp=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                token_count=token_count,
            )

            # 4. Add MirrorGPT analysis if provided
            if mirrorgpt_analysis:
                self._add_mirrorgpt_analysis_to_message(message, mirrorgpt_analysis)

            # Save message
            created_message = await self.dynamodb_service.create_message(message)

            # Update conversation metadata with an ATOMIC counter bump. The
            # chat path writes the user and assistant messages concurrently;
            # the old read-modify-write (read count, +1 in memory, blind SET)
            # let both writes read the same count and drop one increment,
            # starving the summary threshold. ADD applies each increment
            # independently.
            title = (
                conversation.generate_title_from_content(content)
                if not conversation.title
                else None
            )
            await self.dynamodb_service.increment_conversation_activity(
                conversation_id=conversation.conversation_id,
                user_id=conversation.user_id,
                message_delta=1,
                token_delta=token_count or 0,
                title=title,
            )

            logger.debug(f"Added {role} message to conversation {conversation_id}")
            return created_message

        except (ValidationError, NotFoundError):
            raise
        except Exception as e:
            logger.error(
                f"Error adding message with MirrorGPT analysis "
                f"to conversation {conversation_id}: {e}"
            )
            raise InternalServerError(f"Failed to add message: {str(e)}")

    async def add_message(
        self,
        conversation_id: str,
        user_id: str,
        role: Literal["system", "user", "assistant"],
        content: str,
        token_count: Optional[int] = None,
    ) -> ConversationMessage:
        """
        Add a message to a conversation with automatic conversation updates

        Args:
            conversation_id: The conversation ID
            user_id: The user ID (for security)
            role: Message role ('user', 'assistant', 'system')
            content: Message content
            token_count: Optional token count for the message

        Returns:
            ConversationMessage: The created message

        Raises:
            ValidationError: If inputs are invalid
            NotFoundError: If conversation not found
            InternalServerError: If creation fails
        """
        # Delegate to the new method without MirrorGPT analysis
        return await self.add_message_with_mirrorgpt_analysis(
            conversation_id=conversation_id,
            user_id=user_id,
            role=role,
            content=content,
            token_count=token_count,
            mirrorgpt_analysis=None,
        )

    async def update_conversation_summary(
        self, conversation: Conversation
    ) -> Conversation:
        """Persist continuity-memory fields on a conversation record.

        Thin pass-through; the conversation object must already carry the
        new summary fields set by the caller (typically
        ConversationSummarizer).
        """
        try:
            if not conversation.conversation_id or not conversation.user_id:
                raise ValidationError(
                    "conversation_id and user_id required to update summary"
                )
            return await self.dynamodb_service.update_conversation_summary(conversation)
        except ValidationError:
            raise
        except Exception as e:
            logger.error(
                f"Error updating summary for {conversation.conversation_id}: {e}"
            )
            raise InternalServerError(
                f"Failed to update conversation summary: {str(e)}"
            )

    async def get_conversation_history(
        self,
        conversation_id: str,
        user_id: str,
        limit: Optional[int] = None,
        include_system_messages: bool = True,
    ) -> List[ConversationMessage]:
        """
        Get conversation history with filtering options

        Args:
            conversation_id: The conversation ID
            user_id: The user ID (for security)
            limit: Maximum number of messages to return
            include_system_messages: Whether to include system messages

        Returns:
            List[ConversationMessage]: Conversation messages in chronological order

        Raises:
            ValidationError: If inputs are invalid
            NotFoundError: If conversation not found
            InternalServerError: If retrieval fails
        """
        try:
            # Validate inputs
            if not conversation_id or not conversation_id.strip():
                raise ValidationError("Conversation ID is required")
            if not user_id or not user_id.strip():
                raise ValidationError("User ID is required")

            # Verify conversation exists and belongs to user
            await self.get_conversation(conversation_id, user_id)

            # Get messages (use recent messages for better performance)
            if limit and limit <= self.max_context_messages:
                messages = await self.dynamodb_service.get_recent_messages(
                    conversation_id.strip(), limit
                )
            else:
                messages, _ = await self.dynamodb_service.get_conversation_messages(
                    conversation_id.strip(), limit
                )

            # Filter system messages if requested
            if not include_system_messages:
                messages = [msg for msg in messages if msg.role != "system"]

            return messages

        except (ValidationError, NotFoundError):
            raise
        except Exception as e:
            logger.error(f"Error getting conversation history {conversation_id}: {e}")
            raise InternalServerError(f"Failed to get conversation history: {str(e)}")

    async def get_recent_conversations(
        self,
        user_id: str,
        limit: int = 3,
        include_archived: bool = False,
    ) -> List[Conversation]:
        """Return the most-recent conversations as full Conversation objects.

        Distinct from get_user_conversations() which maps down to lightweight
        ConversationSummary. The greeting / continuity flow needs the full
        record (summary, key_themes, open_threads, etc.) to construct
        previous-context for the LLM.
        """
        try:
            if not user_id or not user_id.strip():
                raise ValidationError("User ID is required")
            return await self.dynamodb_service.get_user_conversations(
                user_id.strip(), limit, include_archived
            )
        except ValidationError:
            raise
        except Exception as e:
            logger.error(f"Error getting recent conversations for user {user_id}: {e}")
            raise InternalServerError(f"Failed to get recent conversations: {str(e)}")

    async def get_user_conversations(
        self, user_id: str, limit: int = 50, include_archived: bool = False
    ) -> List[ConversationSummary]:
        """
        Get all conversations for a user as lightweight summaries

        Args:
            user_id: The user ID
            limit: Maximum number of conversations to return
            include_archived: Whether to include archived conversations

        Returns:
            List[ConversationSummary]: User's conversation summaries

        Raises:
            ValidationError: If user ID is invalid
            InternalServerError: If retrieval fails
        """
        try:
            # Validate inputs
            if not user_id or not user_id.strip():
                raise ValidationError("User ID is required")

            conversations = await self.dynamodb_service.get_user_conversations(
                user_id.strip(), limit, include_archived
            )

            # Convert to summaries for better performance
            summaries = [
                ConversationSummary.from_conversation(conv) for conv in conversations
            ]

            logger.debug(f"Retrieved {len(summaries)} conversations for user {user_id}")
            return summaries

        except ValidationError:
            raise
        except Exception as e:
            logger.error(f"Error getting conversations for user {user_id}: {e}")
            raise InternalServerError(f"Failed to get user conversations: {str(e)}")

    async def archive_conversation(self, conversation_id: str, user_id: str) -> bool:
        """
        Archive a conversation (soft delete)

        Args:
            conversation_id: The conversation ID
            user_id: The user ID (for security)

        Returns:
            bool: True if archived successfully

        Raises:
            ValidationError: If inputs are invalid
            NotFoundError: If conversation not found
        """
        try:
            # Validate inputs and verify ownership
            await self.get_conversation(conversation_id, user_id)

            success = await self.dynamodb_service.archive_conversation(
                conversation_id.strip(), user_id.strip()
            )

            if success:
                logger.info(
                    f"Archived conversation {conversation_id} for user {user_id}"
                )

            return success

        except (ValidationError, NotFoundError):
            raise
        except Exception as e:
            logger.error(f"Error archiving conversation {conversation_id}: {e}")
            return False

    async def delete_conversation(self, conversation_id: str, user_id: str) -> bool:
        """
        Delete a conversation and all its messages (hard delete)

        Args:
            conversation_id: The conversation ID
            user_id: The user ID (for security)

        Returns:
            bool: True if deleted successfully

        Raises:
            ValidationError: If inputs are invalid
            NotFoundError: If conversation not found
        """
        try:
            # Validate inputs and verify ownership
            await self.get_conversation(conversation_id, user_id)

            # Read the turns first: once deleted, their ids and timestamps
            # (the keys of any derived pattern evidence) are gone.
            messages = await self._all_messages(conversation_id.strip())

            success = await self.dynamodb_service.delete_conversation(
                conversation_id.strip(), user_id.strip()
            )

            if success:
                logger.info(
                    f"Deleted conversation {conversation_id} for user {user_id}"
                )
                # Reflection Room evidence derived from these turns (§14).
                # Never raises; failures are logged for out-of-band cleanup.
                await erase_conversation_evidence(user_id.strip(), messages)

            return success

        except (ValidationError, NotFoundError):
            raise
        except Exception as e:
            logger.error(f"Error deleting conversation {conversation_id}: {e}")
            return False

    async def _all_messages(self, conversation_id: str) -> List[ConversationMessage]:
        messages: List[ConversationMessage] = []
        next_key: Optional[Dict[str, Any]] = None
        while True:
            page, next_key = await self.dynamodb_service.get_conversation_messages(
                conversation_id, last_evaluated_key=next_key
            )
            messages.extend(page)
            if not next_key:
                return messages

    async def get_ai_context(
        self,
        conversation_id: str,
        user_id: str,
        system_prompt: str,
        current_message: str,
    ) -> List[ChatMessage]:
        """
        Get optimized context for AI including system prompt,
        conversation history, and current message
        OPTIMIZED: Reduced database calls and improved performance

        Args:
            conversation_id: The conversation ID
            user_id: The user ID
            system_prompt: The system prompt to include
            current_message: The current user message

        Returns:
            List[ChatMessage]: Optimized message list for AI context

        Raises:
            ValidationError: If inputs are invalid
            NotFoundError: If conversation not found
        """
        try:
            # OPTIMIZATION: Get recent conversation history with limit for faster query
            # Use a smaller context window for better performance
            limited_context = min(self.max_context_messages, 20)  # Cap at 20 for speed

            messages = await self.get_conversation_history(
                conversation_id,
                user_id,
                limit=limited_context,
                include_system_messages=False,
            )

            # Build AI context efficiently
            ai_messages = [ChatMessage(role="system", content=system_prompt)]

            # Add conversation history (only most recent messages for speed)
            for msg in messages[-10:]:  # Only last 10 messages for context
                ai_messages.append(ChatMessage(role=msg.role, content=msg.content))

            # Add current message
            ai_messages.append(ChatMessage(role="user", content=current_message))

            logger.debug(
                f"Built optimized AI context with {len(ai_messages)} "
                f"messages for conversation {conversation_id}"
            )
            return ai_messages

        except (ValidationError, NotFoundError):
            raise
        except Exception as e:
            logger.error(
                f"Error building AI context for conversation {conversation_id}: {e}"
            )
            raise InternalServerError(f"Failed to build AI context: {str(e)}")

    async def get_messages_with_mirrorgpt_analysis(
        self, conversation_id: str, user_id: str, limit: Optional[int] = None
    ) -> List[ConversationMessage]:
        """
        Get conversation messages that contain MirrorGPT analysis data

        Args:
            conversation_id: The conversation ID
            user_id: The user ID (for security)
            limit: Maximum number of messages to return

        Returns:
            List[ConversationMessage]: Messages with MirrorGPT analysis

        Raises:
            ValidationError: If inputs are invalid
            NotFoundError: If conversation not found
            InternalServerError: If retrieval fails
        """
        try:
            # Get all messages
            messages = await self.get_conversation_history(
                conversation_id, user_id, limit=limit, include_system_messages=False
            )

            # Filter for messages with MirrorGPT analysis
            analyzed_messages = [
                msg for msg in messages if msg.has_mirrorgpt_analysis()
            ]

            logger.debug(
                f"Found {len(analyzed_messages)} messages with MirrorGPT "
                f"analysis in conversation {conversation_id}"
            )
            return analyzed_messages

        except (ValidationError, NotFoundError):
            raise
        except Exception as e:
            logger.error(
                f"Error getting messages with MirrorGPT analysis "
                f"from conversation {conversation_id}: {e}"
            )
            raise InternalServerError(f"Failed to get analyzed messages: {str(e)}")

    async def get_user_mirrorgpt_signals(
        self, user_id: str, limit: int = 20, conversation_id: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """
        Get MirrorGPT analysis signals from user's conversation messages
        This replaces the need for a separate echo_signals table

        Args:
            user_id: The user ID
            limit: Maximum number of signals to return
            conversation_id: Optional specific conversation to search

        Returns:
            List[Dict]: MirrorGPT signal data extracted from messages

        Raises:
            ValidationError: If user ID is invalid
            InternalServerError: If retrieval fails
        """
        try:
            # Validate inputs
            if not user_id or not user_id.strip():
                raise ValidationError("User ID is required")
            if conversation_id:
                signals = await self._get_signals_from_conversation(
                    conversation_id, user_id, limit
                )
            else:
                signals = await self._get_signals_from_all_conversations(user_id, limit)

            # Sort by timestamp (most recent first)
            signals.sort(key=lambda x: x.get("timestamp", ""), reverse=True)

            logger.debug(
                f"Retrieved {len(signals)} MirrorGPT signals for user {user_id}"
            )
            return signals[:limit]

            # Sort by timestamp (most recent first)
            signals.sort(key=lambda x: x.get("timestamp", ""), reverse=True)

            logger.debug(
                f"Retrieved {len(signals)} MirrorGPT signals for user {user_id}"
            )
            return signals[:limit]

        except ValidationError:
            raise
        except Exception as e:
            logger.error(f"Error getting MirrorGPT signals for user {user_id}: {e}")
            raise InternalServerError(f"Failed to get MirrorGPT signals: {str(e)}")

    def _validate_message_inputs(self, conversation_id, user_id, role, content):
        """Validate message structure and content"""
        if not conversation_id or not conversation_id.strip():
            raise ValidationError("Conversation ID is required")
        if not user_id or not user_id.strip():
            raise ValidationError("User ID is required")
        if role not in ["user", "assistant", "system"]:
            raise ValidationError("Role must be 'user', 'assistant', or 'system'")
        if not content or not content.strip():
            raise ValidationError("Message content is required")

    def _add_mirrorgpt_analysis_to_message(self, message, analysis_data):
        """Safely inject MirrorGPT analysis result into message model"""
        try:
            message.add_mirrorgpt_analysis(
                user_id=analysis_data["user_id"],
                session_id=analysis_data["session_id"],
                analysis_result=analysis_data["analysis_result"],
                confidence_scores=analysis_data["confidence_scores"],
                change_analysis=analysis_data.get("change_analysis", {}),
                suggested_practice=analysis_data.get("suggested_practice"),
            )
            logger.debug(f"Added MirrorGPT analysis to message {message.message_id}")
        except Exception as e:
            logger.warning(f"Failed to add MirrorGPT analysis to message: {e}")

    async def _get_signals_from_conversation(self, conversation_id, user_id, limit):
        """Extract signals from a specific conversation session"""
        signals: List[Dict[str, Any]] = []
        messages = await self.get_messages_with_mirrorgpt_analysis(
            conversation_id, user_id, limit * 2
        )
        for message in messages:
            if message.user_id == user_id:
                analysis = message.get_analysis_data()
                if analysis.get("signal_1_emotional_resonance"):
                    signals.append(self._format_signal_data(message, analysis))
            if len(signals) >= limit:
                break
        return signals

    async def _get_signals_from_all_conversations(self, user_id, limit):
        """Crawl across all user conversations to assemble signal history"""
        signals: List[Dict[str, Any]] = []
        conversations = await self.get_user_conversations(user_id, limit=10)
        for conv in conversations:
            if len(signals) >= limit:
                break
            try:
                conv_signals = await self._get_signals_from_conversation(
                    conv.conversation_id, user_id, limit - len(signals)
                )
                signals.extend(conv_signals)
            except Exception as e:
                logger.warning(
                    f"Error getting signals from {conv.conversation_id}: {e}"
                )
        return signals

    def _format_signal_data(self, message, analysis_data):
        """Standardize signal data format for client consumption"""
        return {
            "timestamp": message.timestamp,
            "user_id": message.user_id,
            "session_id": message.session_id or "unknown",
            "conversation_id": message.conversation_id,
            "message_id": message.message_id,
            **analysis_data,
        }

    def _generate_title_from_message(self, message: str) -> str:
        """
        Generate a conversation title from a message

        Args:
            message: The message to generate title from

        Returns:
            str: Generated title
        """
        # Clean and truncate the message for title
        title = message.strip()
        # Remove line breaks and extra spaces
        title = " ".join(title.split())
        # Truncate to reasonable length
        if len(title) > self.conversation_title_max_length:
            title = title[: self.conversation_title_max_length - 3] + "..."

        return title if title else "New Conversation"

    async def update_conversation_title(
        self, conversation_id: str, user_id: str, new_title: str
    ) -> bool:
        """
        Update a conversation's title

        Args:
            conversation_id: The conversation ID
            user_id: The user ID (for security)
            new_title: The new title

        Returns:
            bool: True if updated successfully
        """
        try:
            # Validate and get conversation
            conversation = await self.get_conversation(conversation_id, user_id)

            # Validate new title
            if not new_title or not new_title.strip():
                raise ValidationError("Title cannot be empty")

            # Update title
            conversation.title = new_title.strip()[: self.conversation_title_max_length]
            conversation.updated_at = (
                datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            )

            await self.dynamodb_service.update_conversation(conversation)

            logger.info(f"Updated title for conversation {conversation_id}")
            return True

        except (ValidationError, NotFoundError):
            raise
        except Exception as e:
            logger.error(f"Error updating conversation title {conversation_id}: {e}")
            return False
