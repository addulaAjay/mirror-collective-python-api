"""DynamoDB repo for ``mc_practice_records`` (handoff §13).

rr-1.1 recommendations and completions; see models/practice_record.py for the
key layout. Writes are conditional puts on deterministic ids, so a retried
request with the same idempotency key records nothing new.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

from ..core.exceptions import InternalServerError
from ..core.resource_names import resource_name
from ..models.practice_record import CMP_PREFIX, REC_PREFIX, Completion, Recommendation
from ._base import _RepoBase
from ._serializers import from_ddb

logger = logging.getLogger(__name__)

_TABLE_KEY = "DYNAMODB_PRACTICE_RECORDS_TABLE"
_TABLE_LOCAL_DEFAULT = "mc_practice_records-development"


def _is_conditional_failure(exc: ClientError) -> bool:
    code: str = exc.response.get("Error", {}).get("Code", "")
    return code == "ConditionalCheckFailedException"


class PracticeRecordRepo(_RepoBase):
    def __init__(self, session: Optional[Any] = None):
        super().__init__(session=session)
        self.table_name = resource_name(_TABLE_KEY, _TABLE_LOCAL_DEFAULT)

    # ── low level ─────────────────────────────────────────────────────────

    async def _put_new(self, item: Dict[str, Any]) -> bool:
        """Put if the key is new. False when it already exists."""
        try:
            async with self.session.resource(
                "dynamodb", **self._get_dynamodb_kwargs()
            ) as ddb:
                table = await ddb.Table(self.table_name)
                await table.put_item(
                    Item=item, ConditionExpression=Attr("sk").not_exists()
                )
            return True
        except ClientError as exc:
            if _is_conditional_failure(exc):
                return False
            logger.error("DDB put error on %s: %s", self.table_name, exc)
            raise InternalServerError("Failed to write practice record") from exc

    async def _get(self, user_id: str, sk: str) -> Optional[Dict[str, Any]]:
        try:
            async with self.session.resource(
                "dynamodb", **self._get_dynamodb_kwargs()
            ) as ddb:
                table = await ddb.Table(self.table_name)
                response = await table.get_item(Key={"user_id": user_id, "sk": sk})
            item = response.get("Item")
            return from_ddb(item) if item else None
        except ClientError as exc:
            logger.error("DDB get error on %s: %s", self.table_name, exc)
            raise InternalServerError("Failed to read practice record") from exc

    # ── recommendations ───────────────────────────────────────────────────

    async def create_recommendation(self, rec: Recommendation, ttl: int) -> bool:
        return await self._put_new(rec.to_item(ttl))

    async def get_recommendation(
        self, user_id: str, recommendation_id: str, now: datetime
    ) -> Optional[Recommendation]:
        """The live recommendation, or None. DynamoDB deletes TTL'd rows
        lazily, so an expired row is treated as gone."""
        item = await self._get(user_id, REC_PREFIX + recommendation_id)
        if item is None:
            return None
        ttl = item.get("ttl")
        if ttl is not None and int(ttl) <= int(now.timestamp()):
            return None
        return Recommendation.from_item(item)

    # ── completions ───────────────────────────────────────────────────────

    async def create_completion(self, completion: Completion) -> bool:
        return await self._put_new(completion.to_item())

    async def get_completion(
        self, user_id: str, completion_id: str
    ) -> Optional[Completion]:
        item = await self._get(user_id, CMP_PREFIX + completion_id)
        return Completion.from_item(item) if item else None

    async def list_completions(self, user_id: str) -> List[Completion]:
        """Every accepted completion of the user (cooldown + ranking input)."""
        items: List[Dict[str, Any]] = []
        try:
            async with self.session.resource(
                "dynamodb", **self._get_dynamodb_kwargs()
            ) as ddb:
                table = await ddb.Table(self.table_name)
                kwargs: Dict[str, Any] = {
                    "KeyConditionExpression": Key("user_id").eq(user_id)
                    & Key("sk").begins_with(CMP_PREFIX)
                }
                while True:
                    response = await table.query(**kwargs)
                    items.extend(response.get("Items") or [])
                    last = response.get("LastEvaluatedKey")
                    if not last:
                        break
                    kwargs["ExclusiveStartKey"] = last
        except ClientError as exc:
            logger.error("DDB query error on %s: %s", self.table_name, exc)
            raise InternalServerError("Failed to list practice completions") from exc
        return [Completion.from_item(from_ddb(i)) for i in items]

    async def replace_completion(self, completion: Completion) -> bool:
        """Overwrite an existing completion (feedback). False if it is gone."""
        try:
            async with self.session.resource(
                "dynamodb", **self._get_dynamodb_kwargs()
            ) as ddb:
                table = await ddb.Table(self.table_name)
                await table.put_item(
                    Item=completion.to_item(),
                    ConditionExpression=Attr("sk").exists(),
                )
            return True
        except ClientError as exc:
            if _is_conditional_failure(exc):
                return False
            logger.error("DDB put error on %s: %s", self.table_name, exc)
            raise InternalServerError("Failed to update practice completion") from exc
