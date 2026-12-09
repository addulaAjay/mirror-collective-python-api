"""Find Reflection Room data left by deleted accounts. Read-only by default.

One-off operator tool (M2b); not deployed (serverless packages src/ only).
Accounts deleted before the erasure cascade (#194) was deployed kept their
Reflection Room rows. This lists the owner ids found in the Reflection Room
tables whose Cognito user no longer exists, with row counts per table.

    # 1. find (default): scans the 7 tables and lists the pool; writes nothing
    python -m scripts.find_unerased_rr_accounts --stage production-v2 \\
        --user-pool-id us-east-1_XXXX --output orphans.txt
    # 2. review orphans.txt, then enqueue erasure jobs for the reviewed ids
    python -m scripts.find_unerased_rr_accounts --stage production-v2 \\
        --user-pool-id us-east-1_XXXX --ids-file orphans.txt \\
        --execute --confirm production-v2

Never deletes anything itself. --execute only sends account-erasure messages
(the same body DELETE /api/auth/account sends) to the stage's existing
account-erasure queue, and only for ids that are both in the reviewed file
and still orphaned on a fresh scan. The accountErasure job does the delete,
with its retries, DLQ and alarms (docs/reflection-room-v1_1/ACCOUNT_ERASURE.md).

Guards against a wrong --user-pool-id, which would make every owner look
deleted: an empty pool is refused, and --execute is refused when more than
--max-orphan-ratio of the owners look deleted.

Owners with only the ``~erased`` marker left were already erased and are not
listed. Owners with the marker whose Cognito user still exists are reported
separately as "marked erased but login still live": their deletion stopped
after the data was gated (the Cognito delete failed). They are never enqueued;
finish the Cognito delete by hand. The scans are eventually consistent; a just-deleted account may be
missed until the next run, and re-enqueueing an id is harmless (every
erasure step is idempotent).

Exit codes: 0 ok, 1 a send failed, 2 refused.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, FrozenSet, Iterator, List, Optional, Sequence, Tuple

from scripts.tester_migration.spec import stage_name
from src.app.models.pattern_observation import ERASED_SK
from src.app.services.account_erasure import QUEUE_KEY, ErasureMessage

OBSERVATIONS_KEY = "DYNAMODB_PATTERN_OBSERVATIONS_TABLE"

# Every table AccountErasure's default_steps() erases. (resource_names key,
# whether the observations ~erased marker must be ignored.)
TARGETS: Tuple[Tuple[str, bool], ...] = (
    (OBSERVATIONS_KEY, True),
    ("DYNAMODB_PATTERN_SNAPSHOTS_TABLE", False),
    ("DYNAMODB_PRACTICE_RECORDS_TABLE", False),
    ("DYNAMODB_PRACTICE_COMPLETIONS_TABLE", False),
    ("DYNAMODB_USER_PERSONALIZATION_TABLE", False),
    ("DYNAMODB_ECHO_LOOP_STATE_TABLE", False),
    ("DYNAMODB_REFLECTION_SESSIONS_TABLE", False),
)
OWNER_ATTR = "user_id"
SORT_ATTR = "sk"

_STAGE_RE = re.compile(r"^[a-z][a-z0-9-]{1,30}$")
DEFAULT_MAX_ORPHAN_RATIO = 0.5
EXIT_OK, EXIT_SEND_FAILED, EXIT_REFUSED = 0, 1, 2


@dataclass(frozen=True)
class Found:
    # owner id -> {table key -> rows}; only owners whose Cognito user is gone
    owners: Dict[str, Dict[str, int]]
    live_users: int
    total_owners: int
    rows_per_table: Dict[str, int] = field(default_factory=dict)
    owners_per_table: Dict[str, int] = field(default_factory=dict)
    # ~erased marker written but the Cognito user still exists: the account
    # deletion stopped after gating the data (e.g. the Cognito delete failed).
    # Reported only; the person can still sign in, so it needs a human.
    marked_but_live: List[str] = field(default_factory=list)

    @property
    def orphan_ratio(self) -> float:
        return len(self.owners) / self.total_owners if self.total_owners else 0.0


def _stage(value: str) -> str:
    if not _STAGE_RE.match(value):
        raise argparse.ArgumentTypeError(f"invalid stage {value!r}")
    return value


def _scan_owners(
    table: Any, skip_marker: bool, markers: Optional[set] = None
) -> Iterator[str]:
    """Paginated scan projecting only the owner (and sort key), one id per row.

    With skip_marker, ``~erased`` marker rows are not yielded; their owners
    are added to ``markers`` when given."""
    names = {"#u": OWNER_ATTR}
    if skip_marker:
        names["#s"] = SORT_ATTR
    kwargs: Dict[str, Any] = {
        "ProjectionExpression": ", ".join(names),
        "ExpressionAttributeNames": names,
    }
    while True:
        page = table.scan(**kwargs)
        for item in page.get("Items") or []:
            owner = item.get(OWNER_ATTR)
            if not owner:
                continue
            if skip_marker and item.get(SORT_ATTR) == ERASED_SK:
                if markers is not None:
                    markers.add(str(owner))
                continue
            yield str(owner)
        last = page.get("LastEvaluatedKey")
        if not last:
            return
        kwargs["ExclusiveStartKey"] = last


def live_subs(cognito: Any, pool_id: str) -> FrozenSet[str]:
    """Every user in the pool, in any status (disabled users still exist)."""
    subs: set = set()
    kwargs: Dict[str, Any] = {"UserPoolId": pool_id, "AttributesToGet": ["sub"]}
    while True:
        page = cognito.list_users(**kwargs)
        for user in page.get("Users") or []:
            subs.update(
                a["Value"] for a in user.get("Attributes") or [] if a["Name"] == "sub"
            )
        token = page.get("PaginationToken")
        if not token:
            return frozenset(subs)
        kwargs["PaginationToken"] = token


def find_orphans(dynamodb: Any, cognito: Any, *, stage: str, pool_id: str) -> Found:
    live = live_subs(cognito, pool_id)
    rows: Dict[str, Dict[str, int]] = defaultdict(dict)
    markers: set = set()
    for key, skip_marker in TARGETS:
        table = dynamodb.Table(stage_name(key, stage))
        for owner in _scan_owners(table, skip_marker, markers):
            rows[owner][key] = rows[owner].get(key, 0) + 1
    orphans = {o: dict(t) for o, t in sorted(rows.items()) if o not in live}
    rows_per_table: Dict[str, int] = defaultdict(int)
    owners_per_table: Dict[str, int] = defaultdict(int)
    for tables in orphans.values():
        for key, count in tables.items():
            rows_per_table[key] += count
            owners_per_table[key] += 1
    return Found(
        owners=orphans,
        live_users=len(live),
        total_owners=len(rows),
        rows_per_table=dict(rows_per_table),
        owners_per_table=dict(owners_per_table),
        marked_but_live=sorted(markers & live),
    )


def _report(found: Found, stage: str) -> None:
    print(
        f"cognito users: {found.live_users}; reflection room owners: "
        f"{found.total_owners}; orphaned owners: {len(found.owners)}"
    )
    for key, _ in TARGETS:
        print(
            f"  {stage_name(key, stage)}: {found.rows_per_table.get(key, 0)} rows, "
            f"{found.owners_per_table.get(key, 0)} owners"
        )
    for owner, tables in found.owners.items():
        detail = ", ".join(f"{k}={n}" for k, n in tables.items())
        print(f"  {owner}: {detail}")
    print(f"marked erased but login still live: {len(found.marked_but_live)}")
    for owner in found.marked_but_live:
        print(f"  {owner} (finish the Cognito delete by hand; see ACCOUNT_ERASURE.md)")


def _read_ids(path: str) -> List[str]:
    with open(path, encoding="utf-8") as fh:
        return [line.strip() for line in fh if line.strip()]


def _write_ids(path: str, ids: Sequence[str]) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        fh.writelines(f"{i}\n" for i in ids)
    print(f"wrote {len(ids)} ids to {path}")


def enqueue(sqs: Any, stage: str, ids: Sequence[str]) -> int:
    """Send one erasure message per id; returns how many sends failed."""
    queue_url = sqs.get_queue_url(QueueName=stage_name(QUEUE_KEY, stage))["QueueUrl"]
    failed = 0
    for user_id in ids:
        body = ErasureMessage.for_user(user_id, datetime.now(timezone.utc)).to_body()
        try:
            sqs.send_message(QueueUrl=queue_url, MessageBody=body)
            print(f"queued {user_id}")
        except Exception as exc:  # noqa: BLE001 — report every failure, go on
            failed += 1
            print(f"FAILED {user_id}: {type(exc).__name__}", file=sys.stderr)
    return failed


def _parse(argv: List[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--stage", type=_stage, required=True)
    parser.add_argument("--user-pool-id", required=True)
    parser.add_argument("--output", help="write the orphaned ids, one per line")
    parser.add_argument(
        "--ids-file", help="reviewed ids (from --output); required for --execute"
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="enqueue erasure jobs (default: dry run, nothing is sent)",
    )
    parser.add_argument("--confirm", help="must equal --stage for --execute")
    parser.add_argument(
        "--max-orphan-ratio", type=float, default=DEFAULT_MAX_ORPHAN_RATIO
    )
    parser.add_argument("--region", default="us-east-1")
    return parser.parse_args(argv)


def _refuse(message: str) -> int:
    print(f"refusing: {message}", file=sys.stderr)
    return EXIT_REFUSED


def _execute(args: argparse.Namespace, found: Found, sqs: Any) -> int:
    if found.orphan_ratio > args.max_orphan_ratio:
        return _refuse(
            f"{found.orphan_ratio:.0%} of owners look deleted (max "
            f"{args.max_orphan_ratio:.0%}); wrong pool for {args.stage}?"
        )
    targets = []
    for user_id in _read_ids(args.ids_file):
        if user_id in found.owners:
            targets.append(user_id)
        else:
            print(f"skipped {user_id} (not orphaned now)")
    failed = enqueue(sqs, args.stage, targets)
    print(f"queued {len(targets) - failed} of {len(targets)}")
    return EXIT_SEND_FAILED if failed else EXIT_OK


def main(
    argv: List[str],
    dynamodb: Optional[Any] = None,
    cognito: Optional[Any] = None,
    sqs: Optional[Any] = None,
) -> int:
    args = _parse(argv)
    if args.execute and args.confirm != args.stage:
        return _refuse(f"--execute needs --confirm {args.stage}")
    if args.execute and not args.ids_file:
        return _refuse("--execute needs --ids-file with the reviewed ids")
    if dynamodb is None or cognito is None or sqs is None:
        import boto3

        session = boto3.session.Session(region_name=args.region)
        dynamodb = dynamodb or session.resource("dynamodb")
        cognito = cognito or session.client("cognito-idp")
        sqs = sqs or session.client("sqs")

    print(f"{'EXECUTE' if args.execute else 'DRY RUN'} stage={args.stage}")
    found = find_orphans(dynamodb, cognito, stage=args.stage, pool_id=args.user_pool_id)
    if not found.live_users:
        return _refuse(f"pool {args.user_pool_id} has no users; wrong pool?")
    _report(found, args.stage)
    if args.output:
        _write_ids(args.output, list(found.owners))
    if not args.execute:
        return EXIT_OK
    return _execute(args, found, sqs)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
