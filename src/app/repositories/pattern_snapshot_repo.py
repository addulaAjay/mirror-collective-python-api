"""DynamoDB repo for ``mc_pattern_snapshots`` (handoff §7, §13).

Published rr-1.1 snapshots, immutable once written. PK ``user_id``, SK:

  current               pointer to the latest snapshot (full payload inline so
                        the hot read is one GetItem); no TTL
  snap#<snapshot_id>    history row per published version; TTL'd

Publishing is optimistic: the pointer write is conditional on the version the
publisher read, so two concurrent publishers cannot both win and an older
build can never overwrite a newer pointer. The history row is written only by
the winner, after the pointer.

Invalidation (evidence deletion, handoff §14): ``invalidate`` marks the
pointer ``invalidated_at`` and bumps its version (creating a bare pointer if
none exists yet). ``get_current`` then returns None, so pointer-only readers
(the chat preflight) stop showing patterns built from deleted evidence at
once, and any publisher that read the pointer before the deletion loses its
compare-and-set. The next ``PatternSnapshotService.current`` (GET
/echo/snapshot, practice) reads ``get_pointer``, rebuilds and republishes.

The payload never contains raw chat text (handoff §7): only families, scores,
labels, configured copy and tags.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

from ..core.exceptions import InternalServerError
from ..core.resource_names import resource_name
from ..services.patterns.contract import SnapshotV11
from ._base import _RepoBase

logger = logging.getLogger(__name__)

_TABLE_KEY = "DYNAMODB_PATTERN_SNAPSHOTS_TABLE"
_TABLE_LOCAL_DEFAULT = "mc_pattern_snapshots-development"
CURRENT_SK = "current"
_HISTORY_PREFIX = "snap#"
# History is audit/debug (E1 demo, developer view); recommendations only ever
# resolve the current snapshot, so old rows may expire.
HISTORY_RETENTION = timedelta(days=180)


_MAX_INVALIDATE_ATTEMPTS = 5


@dataclass(frozen=True)
class PublishedSnapshot:
    """A stored snapshot. ``snapshot.motif_session`` is always None in storage:
    the motif session is attached per read (it is not pattern evidence)."""

    snapshot: SnapshotV11
    content_hash: str
    version: int
    previous_snapshot_id: Optional[str]

    def to_item(self, user_id: str, sk: str) -> Dict[str, Any]:
        return {
            "user_id": user_id,
            "sk": sk,
            "snapshot_id": self.snapshot.snapshot_id,
            "version": self.version,
            "content_hash": self.content_hash,
            "previous_snapshot_id": self.previous_snapshot_id or "",
            "config_version": self.snapshot.config_version,
            "payload": self.snapshot.model_dump_json(),
        }

    @classmethod
    def from_item(cls, item: Dict[str, Any]) -> "PublishedSnapshot":
        return cls(
            snapshot=SnapshotV11.model_validate(json.loads(item["payload"])),
            content_hash=str(item["content_hash"]),
            version=int(item["version"]),
            previous_snapshot_id=str(item.get("previous_snapshot_id") or "") or None,
        )


@dataclass(frozen=True)
class SnapshotPointer:
    """The ``current`` row as stored. ``snapshot`` is the last published
    snapshot (None if the pointer was invalidated before any publish); when
    ``invalidated`` it must not be served, only used to chain the next
    version. ``version`` is what the next publish must compare against."""

    version: int
    snapshot: Optional[PublishedSnapshot]
    invalidated: bool


class PatternSnapshotRepo(_RepoBase):
    def __init__(self, session: Optional[Any] = None):
        super().__init__(session=session)
        self.table_name = resource_name(_TABLE_KEY, _TABLE_LOCAL_DEFAULT)

    async def _get(self, user_id: str, sk: str) -> Optional[Dict[str, Any]]:
        try:
            async with self.session.resource(
                "dynamodb", **self._get_dynamodb_kwargs()
            ) as ddb:
                table = await ddb.Table(self.table_name)
                response = await table.get_item(
                    Key={"user_id": user_id, "sk": sk}, ConsistentRead=True
                )
                return response.get("Item")
        except ClientError as exc:
            logger.error("DDB get error on %s: %s", self.table_name, exc)
            raise InternalServerError("Failed to read pattern snapshot") from exc

    async def get_pointer(self, user_id: str) -> Optional[SnapshotPointer]:
        item = await self._get(user_id, CURRENT_SK)
        if not item:
            return None
        return SnapshotPointer(
            version=int(item["version"]),
            snapshot=PublishedSnapshot.from_item(item) if "payload" in item else None,
            invalidated=bool(item.get("invalidated_at")),
        )

    async def get_current(self, user_id: str) -> Optional[PublishedSnapshot]:
        """The servable snapshot, or None if there is none or it was
        invalidated by an evidence deletion and not yet rebuilt."""
        pointer = await self.get_pointer(user_id)
        if pointer is None or pointer.invalidated:
            return None
        return pointer.snapshot

    async def invalidate(self, user_id: str) -> None:
        """Hide the published pointer until the next rebuild (evidence was
        deleted). Bumps the version so a publish built from pre-deletion
        evidence fails its condition. Idempotent; raises on DynamoDB errors."""
        now = datetime.now(timezone.utc).isoformat()
        try:
            async with self.session.resource(
                "dynamodb", **self._get_dynamodb_kwargs()
            ) as ddb:
                table = await ddb.Table(self.table_name)
                for _ in range(_MAX_INVALIDATE_ATTEMPTS):
                    response = await table.get_item(
                        Key={"user_id": user_id, "sk": CURRENT_SK},
                        ConsistentRead=True,
                    )
                    item = response.get("Item")
                    condition: Any
                    if item is None:
                        new_item = {"user_id": user_id, "sk": CURRENT_SK, "version": 1}
                        condition = Attr("sk").not_exists()
                    else:
                        version = int(item["version"])
                        new_item = {**item, "version": version + 1}
                        condition = Attr("version").eq(version)
                    new_item["invalidated_at"] = now
                    try:
                        await table.put_item(
                            Item=new_item, ConditionExpression=condition
                        )
                        logger.info(
                            "rr-1.1 snapshot pointer invalidated version=%d",
                            new_item["version"],
                        )
                        return
                    except ClientError as exc:
                        code = exc.response.get("Error", {}).get("Code")
                        if code != "ConditionalCheckFailedException":
                            raise
                raise InternalServerError("Pattern snapshot kept changing; retry")
        except ClientError as exc:
            logger.error("DDB invalidate error on %s: %s", self.table_name, exc)
            raise InternalServerError("Failed to invalidate pattern snapshot") from exc

    async def get(self, user_id: str, snapshot_id: str) -> Optional[PublishedSnapshot]:
        item = await self._get(user_id, _HISTORY_PREFIX + snapshot_id)
        return PublishedSnapshot.from_item(item) if item else None

    async def publish(
        self,
        user_id: str,
        published: PublishedSnapshot,
        *,
        expected_version: Optional[int],
    ) -> bool:
        """Make ``published`` current. False if another publisher moved first."""
        condition = (
            Attr("sk").not_exists()
            if expected_version is None
            else Attr("version").eq(expected_version)
        )
        history = published.to_item(
            user_id, _HISTORY_PREFIX + published.snapshot.snapshot_id
        )
        history["ttl"] = int(
            (datetime.now(timezone.utc) + HISTORY_RETENTION).timestamp()
        )
        try:
            async with self.session.resource(
                "dynamodb", **self._get_dynamodb_kwargs()
            ) as ddb:
                table = await ddb.Table(self.table_name)
                try:
                    await table.put_item(
                        Item=published.to_item(user_id, CURRENT_SK),
                        ConditionExpression=condition,
                    )
                except ClientError as exc:
                    code = exc.response.get("Error", {}).get("Code")
                    if code == "ConditionalCheckFailedException":
                        return False
                    raise
                await table.put_item(Item=history)
                return True
        except ClientError as exc:
            logger.error("DDB publish error on %s: %s", self.table_name, exc)
            raise InternalServerError("Failed to publish pattern snapshot") from exc

    async def delete_for_user(self, user_id: str) -> int:
        """Account deletion / reset: remove every snapshot row for the user."""
        try:
            async with self.session.resource(
                "dynamodb", **self._get_dynamodb_kwargs()
            ) as ddb:
                table = await ddb.Table(self.table_name)
                keys: List[str] = []
                kwargs: Dict[str, Any] = {
                    "KeyConditionExpression": Key("user_id").eq(user_id)
                }
                while True:
                    response = await table.query(**kwargs)
                    keys.extend(i["sk"] for i in response.get("Items") or [])
                    last = response.get("LastEvaluatedKey")
                    if not last:
                        break
                    kwargs["ExclusiveStartKey"] = last
                for sk in keys:
                    await table.delete_item(Key={"user_id": user_id, "sk": sk})
                return len(keys)
        except ClientError as exc:
            logger.error("DDB delete error on %s: %s", self.table_name, exc)
            raise InternalServerError("Failed to delete pattern snapshots") from exc
