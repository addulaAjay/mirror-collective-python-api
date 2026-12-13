"""DynamoDB repo for ``pledge-votes`` (Mirror Pledge V2).

PK ``cycle_id``, SK ``user_id``. Public methods:

  * ``put_if_absent(vote)`` — one conditional PutItem; returns
    ``(stored_vote, created)``. A retry or a second vote gets the stored row
    back with ``created=False``, so the caller can answer 200 for the same
    cause and 409 for a different one. No TransactWriteItems and no live
    tally: results are counted at close from ``list_for_cycle``.
  * ``get(cycle_id, user_id)`` — strongly consistent
  * ``list_for_cycle(cycle_id)`` — strongly consistent, paginated query of
    the cycle's partition, for counting at close
  * ``delete_for_user(user_id, cycle_ids)`` — account erasure
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Iterable, List, Optional, Tuple, cast

from boto3.dynamodb.conditions import Attr, Key
from boto3.dynamodb.types import TypeDeserializer
from botocore.exceptions import ClientError

from src.app.core.resource_names import resource_name

from ..core.exceptions import InternalServerError
from ..models.pledge import PledgeVote
from ._base import _RepoBase
from ._serializers import from_ddb

logger = logging.getLogger(__name__)

_CONDITION_FAILED = "ConditionalCheckFailedException"
_deserializer = TypeDeserializer()


class PledgeVoteRepo(_RepoBase):
    """DAO for the pledge-votes table."""

    def __init__(self, session: Optional[Any] = None):
        super().__init__(session=session)
        self.table_name = resource_name(
            "DYNAMODB_PLEDGE_VOTES_TABLE", "mc_pledge_votes-development"
        )

    async def put_if_absent(self, vote: PledgeVote) -> Tuple[PledgeVote, bool]:
        try:
            async with self.session.resource(
                "dynamodb", **self._get_dynamodb_kwargs()
            ) as ddb:
                table = await ddb.Table(self.table_name)
                await table.put_item(
                    Item=vote.to_dynamodb_item(),
                    ConditionExpression=Attr("user_id").not_exists(),
                    ReturnValuesOnConditionCheckFailure="ALL_OLD",
                )
            return vote, True
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != _CONDITION_FAILED:
                logger.error("DDB put error on %s: %s", self.table_name, exc)
                raise InternalServerError("Failed to record pledge vote") from exc
            existing = _old_item(cast(Dict[str, Any], exc.response))

        if existing is None:
            existing = await self.get(vote.cycle_id, vote.user_id)
        if existing is None:
            # The row blocked the write and then vanished (account erasure
            # in between). Surface it; a retry will succeed.
            raise InternalServerError("Pledge vote changed concurrently")
        return existing, False

    async def get(self, cycle_id: str, user_id: str) -> Optional[PledgeVote]:
        try:
            async with self.session.resource(
                "dynamodb", **self._get_dynamodb_kwargs()
            ) as ddb:
                table = await ddb.Table(self.table_name)
                response = await table.get_item(
                    Key={"cycle_id": cycle_id, "user_id": user_id},
                    ConsistentRead=True,
                )
        except ClientError as exc:
            logger.error("DDB get error on %s: %s", self.table_name, exc)
            raise InternalServerError("Failed to read pledge vote") from exc
        item = response.get("Item")
        return PledgeVote.from_dynamodb_item(from_ddb(item)) if item else None

    async def list_for_cycle(self, cycle_id: str) -> List[PledgeVote]:
        """Every vote in the cycle, read with strong consistency so a tally
        computed right after close includes every accepted vote."""
        query: Dict[str, Any] = {
            "KeyConditionExpression": Key("cycle_id").eq(cycle_id),
            "ConsistentRead": True,
        }
        votes: List[PledgeVote] = []
        try:
            async with self.session.resource(
                "dynamodb", **self._get_dynamodb_kwargs()
            ) as ddb:
                table = await ddb.Table(self.table_name)
                while True:
                    response = await table.query(**query)
                    votes.extend(
                        PledgeVote.from_dynamodb_item(from_ddb(i))
                        for i in response.get("Items") or []
                    )
                    last = response.get("LastEvaluatedKey")
                    if not last:
                        break
                    query["ExclusiveStartKey"] = last
        except ClientError as exc:
            logger.error("DDB query error on %s: %s", self.table_name, exc)
            raise InternalServerError("Failed to list pledge votes") from exc
        return votes

    async def delete_for_user(self, user_id: str, cycle_ids: Iterable[str]) -> int:
        """Delete the user's vote in each of ``cycle_ids``; returns how many
        existed. Idempotent. Raises on DynamoDB errors so erasure retries."""
        removed = 0
        try:
            async with self.session.resource(
                "dynamodb", **self._get_dynamodb_kwargs()
            ) as ddb:
                table = await ddb.Table(self.table_name)
                for cycle_id in cycle_ids:
                    response = await table.delete_item(
                        Key={"cycle_id": cycle_id, "user_id": user_id},
                        ReturnValues="ALL_OLD",
                    )
                    if response.get("Attributes"):
                        removed += 1
        except ClientError as exc:
            logger.error("DDB delete error on %s: %s", self.table_name, exc)
            raise InternalServerError("Failed to delete pledge votes") from exc
        return removed


def _old_item(response: Dict[str, Any]) -> Optional[PledgeVote]:
    """The stored row DynamoDB returns with a failed condition
    (``ReturnValuesOnConditionCheckFailure=ALL_OLD``), in wire format."""
    raw = response.get("Item")
    if not raw:
        return None
    item = {k: _deserializer.deserialize(v) for k, v in raw.items()}
    return PledgeVote.from_dynamodb_item(from_ddb(item))
