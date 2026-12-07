"""Shared base for Reflection Room V1 repositories.

The four repos share the same DDB connection conventions as the existing
``DynamoDBService`` / ``EchoService`` classes:
  * a single ``aioboto3.Session`` per repo instance
  * env-driven table names (``DYNAMODB_*``)
  * ``DYNAMODB_ENDPOINT_URL`` activates DynamoDB Local with dummy creds

Repos accept an optional ``session`` argument for tests, which can pass an
in-memory shim (see ``tests/_fakes/fake_dynamodb.py``).
"""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Optional, Sequence

import aioboto3
from boto3.dynamodb.conditions import Key

logger = logging.getLogger(__name__)


class _RepoBase:
    """Holds the aioboto3 session + DDB connection params."""

    def __init__(self, session: Optional[Any] = None):
        self.region = os.getenv("AWS_REGION", "us-east-1")
        self.endpoint_url = os.getenv("DYNAMODB_ENDPOINT_URL")
        self.session = session if session is not None else aioboto3.Session()

    def _get_dynamodb_kwargs(self) -> Dict[str, Any]:
        kwargs: Dict[str, Any] = {"region_name": self.region}
        if self.endpoint_url:
            kwargs.update(
                {
                    "endpoint_url": self.endpoint_url,
                    "aws_access_key_id": "dummy",  # nosec
                    "aws_secret_access_key": "dummy",  # nosec
                }
            )
        return kwargs

    async def _delete_user_rows(
        self,
        table_name: str,
        user_id: str,
        key_attrs: Sequence[str],
        *,
        index_name: Optional[str] = None,
    ) -> int:
        """Remove every row whose ``user_id`` is ``user_id``; returns the count.

        For account deletion (handoff §14). Collects the keys with a paginated
        query (strongly consistent on the base table; a GSI cannot be), then
        deletes them with ``batch_writer`` (25 per request). Idempotent: a
        second call finds nothing and returns 0. Raises on DynamoDB errors so
        the caller can retry.
        """
        names = {f"#k{i}": attr for i, attr in enumerate(key_attrs)}
        query: Dict[str, Any] = {
            "KeyConditionExpression": Key("user_id").eq(user_id),
            "ProjectionExpression": ", ".join(names),
            "ExpressionAttributeNames": names,
        }
        if index_name is None:
            query["ConsistentRead"] = True
        else:
            query["IndexName"] = index_name
        keys: List[Dict[str, Any]] = []
        async with self.session.resource(
            "dynamodb", **self._get_dynamodb_kwargs()
        ) as ddb:
            table = await ddb.Table(table_name)
            while True:
                response = await table.query(**query)
                for item in response.get("Items") or []:
                    keys.append({attr: item[attr] for attr in key_attrs})
                last = response.get("LastEvaluatedKey")
                if not last:
                    break
                query["ExclusiveStartKey"] = last
            async with table.batch_writer() as batch:
                for key in keys:
                    await batch.delete_item(Key=key)
        return len(keys)
