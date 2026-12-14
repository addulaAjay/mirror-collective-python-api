"""DynamoDB repo for ``pledge-cycles`` (Mirror Pledge V2).

PK ``cycle_id``; one small row per quarter, written by the operator CLI and
read by the pledge routes (both arrive in B2). Public methods:

  * ``get(cycle_id)``
  * ``create(cycle)`` — refuses to overwrite an existing cycle
  * ``put(cycle)`` — upsert, for operator corrections before voting opens
  * ``list_cycles(include_test=False)`` — every cycle, oldest first
  * ``list_cycle_ids()`` — every id incl. test cycles (account erasure)
  * ``publish_results(cycle_id, winner, tallies, published_at)`` — once only
  * ``update_donation(cycle_id, amount_cents, status, sent_at, receipt_status)``
    — after results; writes the whole donation record

The table holds a handful of rows, so listing is a Scan; there is no GSI.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Mapping, Optional, Sequence

from boto3.dynamodb.conditions import Attr
from botocore.exceptions import ClientError

from src.app.core.resource_names import resource_name

from ..core.exceptions import InternalServerError
from ..models.pledge import (
    PledgeCycle,
    utc_now_iso,
    validate_donation,
    validate_donation_record,
)
from ._base import _RepoBase
from ._serializers import from_ddb, to_ddb

logger = logging.getLogger(__name__)

_CONDITION_FAILED = "ConditionalCheckFailedException"


class PledgeCycleExistsError(Exception):
    """``create`` found a cycle with that id already."""


class PledgeCycleNotFoundError(Exception):
    """No cycle with that id."""


class PledgeCycleUpdateRejected(Exception):
    """The cycle is not in a state that allows this write (e.g. results are
    already published, or a donation before results)."""


def _condition_failed(exc: ClientError) -> bool:
    return exc.response.get("Error", {}).get("Code") == _CONDITION_FAILED


class PledgeCycleRepo(_RepoBase):
    """DAO for the pledge-cycles table."""

    def __init__(self, session: Optional[Any] = None):
        super().__init__(session=session)
        self.table_name = resource_name(
            "DYNAMODB_PLEDGE_CYCLES_TABLE", "mc_pledge_cycles-development"
        )

    async def get(self, cycle_id: str) -> Optional[PledgeCycle]:
        try:
            async with self.session.resource(
                "dynamodb", **self._get_dynamodb_kwargs()
            ) as ddb:
                table = await ddb.Table(self.table_name)
                response = await table.get_item(
                    Key={"cycle_id": cycle_id}, ConsistentRead=True
                )
        except ClientError as exc:
            logger.error("DDB get error on %s: %s", self.table_name, exc)
            raise InternalServerError("Failed to read pledge cycle") from exc
        item = response.get("Item")
        return PledgeCycle.from_dynamodb_item(from_ddb(item)) if item else None

    async def create(self, cycle: PledgeCycle) -> PledgeCycle:
        try:
            await self._put(cycle, Attr("cycle_id").not_exists())
        except ClientError as exc:
            if _condition_failed(exc):
                raise PledgeCycleExistsError(cycle.cycle_id) from exc
            raise
        return cycle

    async def put(self, cycle: PledgeCycle) -> PledgeCycle:
        await self._put(cycle, None)
        return cycle

    async def _put(self, cycle: PledgeCycle, condition: Any) -> None:
        kwargs: Dict[str, Any] = {"Item": to_ddb(cycle.to_dynamodb_item())}
        if condition is not None:
            kwargs["ConditionExpression"] = condition
        try:
            async with self.session.resource(
                "dynamodb", **self._get_dynamodb_kwargs()
            ) as ddb:
                table = await ddb.Table(self.table_name)
                await table.put_item(**kwargs)
        except ClientError as exc:
            if _condition_failed(exc):
                raise
            logger.error("DDB put error on %s: %s", self.table_name, exc)
            raise InternalServerError("Failed to write pledge cycle") from exc

    async def list_cycles(self, include_test: bool = False) -> List[PledgeCycle]:
        """Every cycle sorted by ``vote_opens_at``.

        ``test-`` cycles (production smoke tests) are excluded unless asked
        for; account erasure asks, because testers vote in them too.
        """
        cycles = []
        for raw in await self._scan():
            item = from_ddb(raw)
            if not include_test and _looks_like_test(item):
                continue
            cycles.append(PledgeCycle.from_dynamodb_item(item))
        return sorted(cycles, key=lambda c: (c.vote_opens_at, c.cycle_id))

    async def list_cycle_ids(self) -> List[str]:
        """Every cycle id, test cycles included, without parsing the rows.

        For account erasure: a malformed row must not stop a user's votes
        from being found and deleted.
        """
        items = await self._scan(
            ProjectionExpression="#id", ExpressionAttributeNames={"#id": "cycle_id"}
        )
        return sorted(str(i["cycle_id"]) for i in items if i.get("cycle_id"))

    async def _scan(self, **extra: Any) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        scan: Dict[str, Any] = {"ConsistentRead": True, **extra}
        try:
            async with self.session.resource(
                "dynamodb", **self._get_dynamodb_kwargs()
            ) as ddb:
                table = await ddb.Table(self.table_name)
                while True:
                    response = await table.scan(**scan)
                    items.extend(response.get("Items") or [])
                    last = response.get("LastEvaluatedKey")
                    if not last:
                        break
                    scan["ExclusiveStartKey"] = last
        except ClientError as exc:
            logger.error("DDB scan error on %s: %s", self.table_name, exc)
            raise InternalServerError("Failed to list pledge cycles") from exc
        return items

    async def publish_results(
        self,
        cycle_id: str,
        winner_cause_id: str,
        tallies: Mapping[str, int],
        published_at: str,
    ) -> PledgeCycle:
        """Record the winner and the final tallies. Results never change
        once published, so a second call is rejected."""
        current = await self._require(cycle_id)
        if current.results_published_at is not None:
            raise PledgeCycleUpdateRejected(f"{cycle_id}: results already published")
        # Validates winner and tallies against the candidates.
        updated = current.with_changes(
            winner_cause_id=winner_cause_id,
            tallies=dict(tallies),
            results_published_at=published_at,
            updated_at=utc_now_iso(),
        )
        return await self._update(
            cycle_id,
            {
                "winner_cause_id": updated.winner_cause_id,
                "tallies": dict(updated.tallies or {}),
                "results_published_at": updated.results_published_at,
                "updated_at": updated.updated_at,
            },
            Attr("cycle_id").exists() & Attr("results_published_at").not_exists(),
        )

    async def update_donation(
        self,
        cycle_id: str,
        amount_cents: int,
        status: str,
        sent_at: Optional[str] = None,
        receipt_status: Optional[str] = None,
    ) -> PledgeCycle:
        """Operator-entered donation record: amount, status (pending|
        completed), date sent (UTC, completed only) and receipt status
        (pending|received). Only after results are published — there is no
        recipient before.

        The whole record is written: a ``sent_at``/``receipt_status`` left as
        None is removed from the row, so a stale date can never outlive the
        status it belonged to. Carrying values forward is the caller's job
        (``pledge_admin.plan_donation``)."""
        validate_donation(amount_cents, status, allow_none=False)
        validate_donation_record(status, sent_at, receipt_status)
        optional = {
            "donation_sent_at": sent_at,
            "donation_receipt_status": receipt_status,
        }
        return await self._update(
            cycle_id,
            {
                "donation_amount_cents": amount_cents,
                "donation_status": status,
                **{k: v for k, v in optional.items() if v is not None},
                "updated_at": utc_now_iso(),
            },
            Attr("cycle_id").exists() & Attr("results_published_at").exists(),
            remove=[k for k, v in optional.items() if v is None],
        )

    async def _require(self, cycle_id: str) -> PledgeCycle:
        cycle = await self.get(cycle_id)
        if cycle is None:
            raise PledgeCycleNotFoundError(cycle_id)
        return cycle

    async def _update(
        self,
        cycle_id: str,
        values: Dict[str, Any],
        condition: Any,
        remove: Sequence[str] = (),
    ) -> PledgeCycle:
        names = {f"#a{i}": name for i, name in enumerate(values)}
        names.update({f"#r{i}": name for i, name in enumerate(remove)})
        expr_values = {f":v{i}": to_ddb(v) for i, v in enumerate(values.values())}
        expression = "SET " + ", ".join(f"#a{i} = :v{i}" for i in range(len(values)))
        if remove:
            expression += " REMOVE " + ", ".join(f"#r{i}" for i in range(len(remove)))
        try:
            async with self.session.resource(
                "dynamodb", **self._get_dynamodb_kwargs()
            ) as ddb:
                table = await ddb.Table(self.table_name)
                response = await table.update_item(
                    Key={"cycle_id": cycle_id},
                    UpdateExpression=expression,
                    ExpressionAttributeNames=names,
                    ExpressionAttributeValues=expr_values,
                    ConditionExpression=condition,
                    ReturnValues="ALL_NEW",
                )
        except ClientError as exc:
            if _condition_failed(exc):
                raise PledgeCycleUpdateRejected(cycle_id) from exc
            logger.error("DDB update error on %s: %s", self.table_name, exc)
            raise InternalServerError("Failed to update pledge cycle") from exc
        return PledgeCycle.from_dynamodb_item(from_ddb(response["Attributes"]))


def _looks_like_test(item: Mapping[str, Any]) -> bool:
    """Prefix or flag: either one hides the row from real queries."""
    return bool(item.get("is_test")) or str(item.get("cycle_id", "")).startswith(
        "test-"
    )
