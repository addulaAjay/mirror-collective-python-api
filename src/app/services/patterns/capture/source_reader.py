"""Re-reads a saved chat turn for the capture consumer.

The queue carries identifiers only, so the consumer reads the message as it
is stored now. Ownership is checked against the conversations table (the
messages table does not record the owner), and a message that is missing, in
someone else's conversation, or under a different id is reported as absent —
the processor treats that as a deletion. Reads are strongly consistent: the
consumer can run seconds after the chat write, and an eventually consistent
miss would be mistaken for a deletion and tombstone the turn for good.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from ....core.exceptions import InternalServerError
from ....core.resource_names import resource_name
from ....repositories._base import _RepoBase
from ..extractor import ContextTurn
from .message import CaptureMessage

logger = logging.getLogger(__name__)

CONTEXT_TURNS = 6


@dataclass(frozen=True)
class SavedChatTurn:
    message_id: str
    role: str
    text: str
    version: int


class ChatSourceReader(_RepoBase):
    def __init__(self, session: Optional[Any] = None):
        super().__init__(session=session)
        self.messages_table = resource_name(
            "DYNAMODB_MESSAGES_TABLE", "conversation_messages"
        )
        self.conversations_table = resource_name(
            "DYNAMODB_CONVERSATIONS_TABLE", "conversations"
        )

    async def _get(self, table_name: str, key: Dict[str, Any]) -> Optional[Dict]:
        try:
            async with self.session.resource(
                "dynamodb", **self._get_dynamodb_kwargs()
            ) as ddb:
                table = await ddb.Table(table_name)
                response = await table.get_item(Key=key, ConsistentRead=True)
                return response.get("Item")
        except ClientError as exc:
            logger.error("DDB get error on %s: %s", table_name, exc)
            raise InternalServerError("Failed to read capture source") from exc

    async def load(self, msg: CaptureMessage) -> Optional[SavedChatTurn]:
        """The saved turn, or None if it no longer exists for this owner."""
        conversation = await self._get(
            self.conversations_table,
            {"conversation_id": msg.conversation_id, "user_id": msg.user_id},
        )
        if not conversation:
            return None
        item = await self._get(
            self.messages_table,
            {"conversation_id": msg.conversation_id, "timestamp": msg.message_ts},
        )
        if not item or item.get("message_id") != msg.source_id:
            return None
        return SavedChatTurn(
            message_id=str(item["message_id"]),
            role=str(item.get("role", "")),
            text=str(item.get("content") or ""),
            version=int(item.get("version") or 1),
        )

    async def context_before(
        self, msg: CaptureMessage, limit: int = CONTEXT_TURNS
    ) -> Tuple[ContextTurn, ...]:
        """Up to ``limit`` earlier user/assistant turns, oldest first."""
        try:
            async with self.session.resource(
                "dynamodb", **self._get_dynamodb_kwargs()
            ) as ddb:
                table = await ddb.Table(self.messages_table)
                response = await table.query(
                    KeyConditionExpression=Key("conversation_id").eq(
                        msg.conversation_id
                    )
                    & Key("timestamp").lt(msg.message_ts),
                    ScanIndexForward=False,
                    Limit=limit * 2,
                    ConsistentRead=True,
                )
        except ClientError as exc:
            logger.error("DDB query error on %s: %s", self.messages_table, exc)
            raise InternalServerError("Failed to read capture context") from exc
        turns = [
            ContextTurn(role=i["role"], text=str(i.get("content") or ""))
            for i in response.get("Items") or []
            if i.get("role") in ("user", "assistant")
        ][:limit]
        return tuple(reversed(turns))
