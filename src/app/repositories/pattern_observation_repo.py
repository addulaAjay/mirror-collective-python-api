"""DynamoDB repo for ``mc_pattern_observations`` (handoff §4, §13).

Storage rules enforced here:
  * at most one observation per family per source version
  * replaying the same source version rewrites identical rows (no new evidence)
  * a newer version supersedes older ones; an older version arriving late is
    ignored (returns False) and never overwrites the newer result
  * deleting a source removes its observations and leaves a tombstone so a
    queued result can't resurrect it
  * an extraction error is recorded as a source marker, never as observations
  * erasing a user (account deletion) removes every row and leaves a marker so
    a result queued before the deletion can't write after it
  * a queued source has a ``pending`` marker until it is processed; the
    marker never overwrites a processed one, and a Retry flips an ``error`` /
    timed-out ``pending`` marker back to ``pending`` with a conditional write
    so concurrent Retries enqueue at most once (``requeue``)

Concurrency with deletion (write-then-recheck, no transactions):
  * deleters (``delete_source``, ``erase_user``) write their tombstone/marker
    FIRST, then query and delete the rows;
  * ``save_source_result`` writes its rows, then re-reads the tombstone and
    marker and removes what it wrote if either now exists.
With strongly consistent reads, any interleaving ends with no observation
next to a tombstone: either the writer's recheck sees the tombstone, or the
writer's rows were already stored before the tombstone and so before the
deleter's query, which then finds and deletes them.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

from ..core.exceptions import InternalServerError
from ..core.resource_names import resource_name
from ..models.pattern_observation import (
    ERASED_SK,
    REQUEUE_SK,
    SOURCE_SUFFIX,
    TOMBSTONE_SUFFIX,
    ObservationRecord,
    SourceRecord,
    format_ts,
    source_prefix,
    version_prefix,
)
from ._base import _RepoBase
from ._serializers import from_ddb, to_ddb

logger = logging.getLogger(__name__)

_TABLE_KEY = "DYNAMODB_PATTERN_OBSERVATIONS_TABLE"
_TABLE_LOCAL_DEFAULT = "mc_pattern_observations-development"
_LOOKBACK_PAGE = 25


@dataclass(frozen=True)
class EvidenceWindow:
    """Current observations and source markers with observed_at ≥ since."""

    observations: Tuple[ObservationRecord, ...]
    sources: Tuple[SourceRecord, ...]


def _condition_failed(exc: ClientError) -> bool:
    code = exc.response.get("Error", {}).get("Code")
    return code == "ConditionalCheckFailedException"


def _version_of(sk: str) -> Optional[int]:
    """Version from an observation/source sort key; None for a tombstone."""
    parts = sk.split("#")
    if len(parts) < 4:
        return None
    try:
        return int(parts[2])
    except ValueError:
        return None


class PatternObservationRepo(_RepoBase):
    def __init__(self, session: Optional[Any] = None):
        super().__init__(session=session)
        self.table_name = resource_name(_TABLE_KEY, _TABLE_LOCAL_DEFAULT)

    # ── low-level helpers ────────────────────────────────────────────────

    async def _query(self, condition: Any) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        try:
            async with self.session.resource(
                "dynamodb", **self._get_dynamodb_kwargs()
            ) as ddb:
                table = await ddb.Table(self.table_name)
                # Strongly consistent: the deletion guards below rely on a
                # query seeing every write that completed before it.
                kwargs: Dict[str, Any] = {
                    "KeyConditionExpression": condition,
                    "ConsistentRead": True,
                }
                while True:
                    response = await table.query(**kwargs)
                    items.extend(from_ddb(i) for i in response.get("Items") or [])
                    last = response.get("LastEvaluatedKey")
                    if not last:
                        return items
                    kwargs["ExclusiveStartKey"] = last
        except ClientError as exc:
            logger.error("DDB query error on %s: %s", self.table_name, exc)
            raise InternalServerError("Failed to query pattern observations") from exc

    async def _put_all(self, items: Sequence[Dict[str, Any]]) -> None:
        try:
            async with self.session.resource(
                "dynamodb", **self._get_dynamodb_kwargs()
            ) as ddb:
                table = await ddb.Table(self.table_name)
                for item in items:
                    await table.put_item(Item=to_ddb(item))
        except ClientError as exc:
            logger.error("DDB put error on %s: %s", self.table_name, exc)
            raise InternalServerError("Failed to write pattern observations") from exc

    async def _put_if(self, item: Dict[str, Any], condition: Any) -> bool:
        """Conditional put; False when the condition does not hold."""
        try:
            async with self.session.resource(
                "dynamodb", **self._get_dynamodb_kwargs()
            ) as ddb:
                table = await ddb.Table(self.table_name)
                await table.put_item(Item=to_ddb(item), ConditionExpression=condition)
                return True
        except ClientError as exc:
            if _condition_failed(exc):
                return False
            logger.error("DDB put error on %s: %s", self.table_name, exc)
            raise InternalServerError("Failed to write pattern observations") from exc

    async def _delete_keys(self, user_id: str, sort_keys: Sequence[str]) -> None:
        try:
            async with self.session.resource(
                "dynamodb", **self._get_dynamodb_kwargs()
            ) as ddb:
                table = await ddb.Table(self.table_name)
                # batch_writer sends up to 25 deletes per request, so erasing
                # a heavy account stays well inside the API timeout.
                async with table.batch_writer() as batch:
                    for sk in sort_keys:
                        await batch.delete_item(Key={"user_id": user_id, "sk": sk})
        except ClientError as exc:
            logger.error("DDB delete error on %s: %s", self.table_name, exc)
            raise InternalServerError("Failed to delete pattern observations") from exc

    async def _source_rows(
        self, user_id: str, observed_at: datetime, source_id: str
    ) -> List[Dict[str, Any]]:
        prefix = source_prefix(observed_at, source_id)
        return await self._query(
            Key("user_id").eq(user_id) & Key("sk").begins_with(prefix)
        )

    # ── public API ───────────────────────────────────────────────────────

    async def save_source_result(
        self, source: SourceRecord, observations: Sequence[ObservationRecord]
    ) -> bool:
        """Persist one processed source version. Returns False if ignored.

        Ignored when the source was deleted or a newer version already exists.
        Observations are written before the source marker so a crash in
        between leaves the source eligible for retry.
        """
        families = [o.loop_family for o in observations]
        if len(set(families)) != len(families):
            raise ValueError("at most one observation per family per source version")
        for o in observations:
            if (o.user_id, o.source_id, o.source_version, o.observed_at) != (
                source.user_id,
                source.source_id,
                source.source_version,
                source.observed_at,
            ):
                raise ValueError("observation does not belong to this source version")

        if await self.is_user_erased(source.user_id):
            logger.info(
                "pattern source %s: user erased; result ignored", source.source_id
            )
            return False
        rows = await self._source_rows(
            source.user_id, source.observed_at, source.source_id
        )
        if any(r["sk"].endswith(TOMBSTONE_SUFFIX) for r in rows):
            logger.info("pattern source %s deleted; result ignored", source.source_id)
            return False
        versions = [v for v in (_version_of(r["sk"]) for r in rows) if v is not None]
        if versions and max(versions) > source.source_version:
            logger.info(
                "pattern source %s v%d superseded by v%d; result ignored",
                source.source_id,
                source.source_version,
                max(versions),
            )
            return False

        # Remove older versions and any stale rows of this version (a retry
        # after an error, or a replay that now finds fewer families).
        stale = [
            r["sk"]
            for r in rows
            if (_version_of(r["sk"]) or 0) < source.source_version
            or (
                _version_of(r["sk"]) == source.source_version
                and r["sk"] not in {o.sk for o in observations}
                and not r["sk"].endswith(SOURCE_SUFFIX)
            )
        ]
        await self._delete_keys(source.user_id, stale)
        await self._put_all([o.to_item() for o in observations])
        await self._put_all([source.to_item()])

        # A deletion may have landed between the checks above and the puts.
        if await self._deleted_since_check(source):
            written = [o.sk for o in observations] + [source.sk]
            await self._delete_keys(source.user_id, written)
            logger.info(
                "pattern source %s deleted during write; result rolled back",
                source.source_id,
            )
            return False
        return True

    async def _deleted_since_check(self, source: SourceRecord) -> bool:
        tombstone = source_prefix(source.observed_at, source.source_id)
        rows = await self._query(
            Key("user_id").eq(source.user_id)
            & Key("sk").eq(tombstone + TOMBSTONE_SUFFIX)
        )
        return bool(rows) or await self.is_user_erased(source.user_id)

    async def get_source(
        self, user_id: str, observed_at: datetime, source_id: str, version: int
    ) -> Optional[SourceRecord]:
        sk = version_prefix(observed_at, source_id, version) + SOURCE_SUFFIX
        rows = await self._query(Key("user_id").eq(user_id) & Key("sk").eq(sk))
        return SourceRecord.from_item(rows[0]) if rows else None

    async def list_active_since(
        self, user_id: str, since: datetime
    ) -> List[ObservationRecord]:
        """Current observations with observed_at ≥ since, oldest first."""
        return list((await self.load_window(user_id, since)).observations)

    async def load_window(self, user_id: str, since: datetime) -> EvidenceWindow:
        """Observations and source markers with observed_at ≥ since, one query."""
        rows = await self._query(
            Key("user_id").eq(user_id) & Key("sk").gte(format_ts(since))
        )
        return EvidenceWindow(
            observations=tuple(
                ObservationRecord.from_item(r)
                for r in rows
                if r.get("kind") == "observation"
            ),
            sources=tuple(
                SourceRecord.from_item(r) for r in rows if r.get("kind") == "source"
            ),
        )

    async def latest_observation_before(
        self, user_id: str, before: datetime, min_confidence: float
    ) -> Optional[ObservationRecord]:
        """Newest observation older than ``before`` with enough confidence.

        Used only to tell "stale" from "no evidence" once everything has aged
        out of the scoring window. Pages newest-first and stops at the first
        match, so it reads a handful of rows rather than the user's history.
        Tombstones and the erasure marker are not observations and are
        skipped; the read is strongly consistent like ``_query`` so a source
        deleted a moment ago is never reported as stale evidence.
        """
        kwargs: Dict[str, Any] = {
            "KeyConditionExpression": Key("user_id").eq(user_id)
            & Key("sk").lt(format_ts(before)),
            "ScanIndexForward": False,
            "Limit": _LOOKBACK_PAGE,
            "ConsistentRead": True,
        }
        try:
            async with self.session.resource(
                "dynamodb", **self._get_dynamodb_kwargs()
            ) as ddb:
                table = await ddb.Table(self.table_name)
                while True:
                    response = await table.query(**kwargs)
                    for raw in response.get("Items") or []:
                        row = from_ddb(raw)
                        if row.get("kind") != "observation":
                            continue
                        rec = ObservationRecord.from_item(row)
                        if rec.confidence >= min_confidence:
                            return rec
                    last = response.get("LastEvaluatedKey")
                    if not last:
                        return None
                    kwargs["ExclusiveStartKey"] = last
        except ClientError as exc:
            logger.error("DDB query error on %s: %s", self.table_name, exc)
            raise InternalServerError("Failed to query pattern observations") from exc

    async def delete_source(
        self, user_id: str, observed_at: datetime, source_id: str
    ) -> int:
        """Remove a source's derived evidence; returns observations removed.

        The tombstone is written first so a concurrent ``save_source_result``
        either sees it on its recheck or has its rows found by the query here.
        """
        tombstone = source_prefix(observed_at, source_id) + TOMBSTONE_SUFFIX
        await self._put_all(
            [
                {
                    "user_id": user_id,
                    "sk": tombstone,
                    "kind": "tombstone",
                    "deleted_at": format_ts(datetime.now(timezone.utc)),
                }
            ]
        )
        rows = await self._source_rows(user_id, observed_at, source_id)
        observations = [r["sk"] for r in rows if r.get("kind") == "observation"]
        await self._delete_keys(
            user_id, [r["sk"] for r in rows if r["sk"] != tombstone]
        )
        return len(observations)

    # ── analysis status markers (pending / Retry) ─────────────────────────

    async def mark_pending(self, record: SourceRecord) -> bool:
        """Record that a source was queued. Never overwrites an existing
        marker, so a duplicate enqueue can't turn a processed source back into
        pending. Returns False when a marker already existed."""
        if record.status != "pending":
            raise ValueError("mark_pending takes a pending marker")
        return await self._put_if(record.to_item(), Attr("sk").not_exists())

    async def clear_pending(
        self, user_id: str, observed_at: datetime, source_id: str, version: int
    ) -> None:
        """Remove a still-pending marker for a source the consumer will not
        process (capture off, not a user turn, account erased)."""
        sk = version_prefix(observed_at, source_id, version) + SOURCE_SUFFIX
        try:
            async with self.session.resource(
                "dynamodb", **self._get_dynamodb_kwargs()
            ) as ddb:
                table = await ddb.Table(self.table_name)
                await table.delete_item(
                    Key={"user_id": user_id, "sk": sk},
                    ConditionExpression=Attr("status").eq("pending"),
                )
        except ClientError as exc:
            if _condition_failed(exc):
                return
            logger.error("DDB delete error on %s: %s", self.table_name, exc)
            raise InternalServerError("Failed to delete pattern observations") from exc

    async def requeue(
        self, seen: SourceRecord, now: datetime
    ) -> Optional[SourceRecord]:
        """Flip a marker the caller read (``error`` or timed-out ``pending``)
        back to ``pending`` for a Retry. Conditional on the marker being
        unchanged since it was read, so of several concurrent Retries exactly
        one wins; the others get None and must not enqueue."""
        if seen.status == "complete":
            raise ValueError("a complete source is never requeued")
        flipped = seen.model_copy(
            update={
                "status": "pending",
                "processed_at": now,
                "retry_count": seen.retry_count + 1,
                "error_code": "",
            }
        )
        unchanged = Attr("status").eq(seen.status) & Attr("processed_at").eq(
            format_ts(seen.processed_at)
        )
        return flipped if await self._put_if(flipped.to_item(), unchanged) else None

    async def restore(self, previous: SourceRecord, flipped: SourceRecord) -> bool:
        """Undo ``requeue`` when the message could not be sent, keeping the
        attempt counted. No-op if the marker moved on meanwhile."""
        reverted = previous.model_copy(update={"retry_count": flipped.retry_count})
        unchanged = Attr("status").eq("pending") & Attr("processed_at").eq(
            format_ts(flipped.processed_at)
        )
        return await self._put_if(reverted.to_item(), unchanged)

    async def claim_requeue_slot(
        self, user_id: str, now: datetime, min_interval: timedelta
    ) -> bool:
        """Per-user Retry rate limit shared by every API container: True at
        most once per ``min_interval`` for a user."""
        item = {
            "user_id": user_id,
            "sk": REQUEUE_SK,
            "kind": "requeue",
            "requeued_at": format_ts(now),
        }
        free = Attr("sk").not_exists() | Attr("requeued_at").lte(
            format_ts(now - min_interval)
        )
        return await self._put_if(item, free)

    async def is_user_erased(self, user_id: str) -> bool:
        rows = await self._query(Key("user_id").eq(user_id) & Key("sk").eq(ERASED_SK))
        return bool(rows)

    async def mark_erased(self, user_id: str) -> None:
        """Write the account's ``~erased`` marker (idempotent, keeps the first
        time). From then on no queued result can write, and the Reflection
        Room routes refuse the account (api/erasure_gate.py)."""
        await self._put_if(
            {
                "user_id": user_id,
                "sk": ERASED_SK,
                "kind": "erased",
                "erased_at": format_ts(datetime.now(timezone.utc)),
            },
            Attr("sk").not_exists(),
        )

    async def erase_user(self, user_id: str) -> int:
        """Account deletion: remove every row and block late queued results.

        Returns the number of rows removed (the erasure marker itself is not
        counted, so a second call returns 0).

        The marker is written first: from then on no queued result can write,
        even if the bulk delete below is cut short.
        """
        await self.mark_erased(user_id)
        rows = await self._query(Key("user_id").eq(user_id))
        doomed = [r["sk"] for r in rows if r["sk"] != ERASED_SK]
        await self._delete_keys(user_id, doomed)
        return len(doomed)

    async def delete_for_user(self, user_id: str) -> int:
        """Account deletion: remove every row for the user."""
        rows = await self._query(Key("user_id").eq(user_id))
        await self._delete_keys(user_id, [r["sk"] for r in rows])
        return len(rows)
