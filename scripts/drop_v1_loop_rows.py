"""Delete the V1 quiz-seeded Reflection Room loop rows. Dry run by default.

One-off operator tool (issue 4); not deployed (serverless packages src/ only).

    # 1. count only (default; reads keys, writes nothing)
    python -m scripts.drop_v1_loop_rows --stage production-v2
    # 2. delete, after reading the counts
    python -m scripts.drop_v1_loop_rows --stage production-v2 \\
        --execute --confirm production-v2

Why every row of the echo-loop-state table: its rows were written only by the
V1 quiz seeder (reflection_routes._seed_loops_for_session) or by the dev seed
endpoint (POST /dev/echo/loop-state), and the V1 practice-completion updater
only mutated existing rows. The dev seeder was never reliably off in the
deployed Lambda (its gate read ENVIRONMENT, which serverless.yml does not
set), so until #190 (which removes it) is deployed it can still add rows.
Either way no row is user-authored text, which conflicts with the locked
decision that loop patterns come only from the user's own words, so dropping
them all is correct. rr-1.1 evidence lives in other tables and is untouched.

Run only after the backend change that removes quiz seeding and the dev seeder
(#190) is deployed; before that, the next quiz or seeder call would write new
rows. The table itself is kept (CloudFormation owns it, with PITR, so deleted
rows stay recoverable for the PITR window).

Exit codes: 0 ok, 1 rows remain after --execute, 2 refused.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from typing import Any, Dict, Iterator, List, Optional, Tuple

from scripts.tester_migration.spec import stage_name

# (resource_names key, expected key schema). Only tables proven to hold
# nothing but quiz-seeded V1 loop state belong here.
TARGETS: Tuple[Tuple[str, Tuple[str, str]], ...] = (
    ("DYNAMODB_ECHO_LOOP_STATE_TABLE", ("user_id", "loop_id")),
)
_STAGE_RE = re.compile(r"^[a-z][a-z0-9-]{1,30}$")
EXIT_OK, EXIT_REMAINING, EXIT_REFUSED = 0, 1, 2


@dataclass(frozen=True)
class TableResult:
    name: str
    found: int
    deleted: int
    remaining: Optional[int]


def _stage(value: str) -> str:
    if not _STAGE_RE.match(value):
        raise argparse.ArgumentTypeError(f"invalid stage {value!r}")
    return value


def target_tables(stage: str) -> List[str]:
    return [stage_name(key, stage) for key, _ in TARGETS]


def _scan_keys(table: Any, keys: Tuple[str, str]) -> Iterator[Dict[str, Any]]:
    """Key-only paginated scan."""
    names = {f"#k{i}": k for i, k in enumerate(keys)}
    kwargs: Dict[str, Any] = {
        "ProjectionExpression": ", ".join(names),
        "ExpressionAttributeNames": names,
    }
    while True:
        page = table.scan(**kwargs)
        for item in page.get("Items") or []:
            yield {k: item[k] for k in keys}
        last = page.get("LastEvaluatedKey")
        if not last:
            return
        kwargs["ExclusiveStartKey"] = last


def _key_schema_matches(table: Any, keys: Tuple[str, str]) -> bool:
    schema = {k["KeyType"]: k["AttributeName"] for k in table.key_schema}
    return (schema.get("HASH"), schema.get("RANGE")) == keys


def _process(
    table: Any, name: str, keys: Tuple[str, str], execute: bool
) -> TableResult:
    rows = list(_scan_keys(table, keys))
    print(f"{name}: {len(rows)} rows")
    if not execute:
        return TableResult(name, len(rows), 0, None)
    # batch_writer groups deletes into 25-item BatchWriteItem calls and
    # re-sends unprocessed items.
    with table.batch_writer() as batch:
        for key in rows:
            batch.delete_item(Key=key)
    remaining = sum(1 for _ in _scan_keys(table, keys))
    print(f"{name}: deleted {len(rows)}, remaining {remaining}")
    return TableResult(name, len(rows), len(rows), remaining)


def _parse(argv: List[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--stage", type=_stage, required=True)
    parser.add_argument(
        "--execute", action="store_true", help="delete (default is a dry run)"
    )
    parser.add_argument(
        "--confirm", default=None, help="must equal --stage for --execute"
    )
    parser.add_argument("--region", default="us-east-1")
    return parser.parse_args(argv)


def main(argv: List[str], dynamodb: Optional[Any] = None) -> int:
    args = _parse(argv)
    if args.execute and args.confirm != args.stage:
        print(f"refusing: --execute needs --confirm {args.stage}", file=sys.stderr)
        return EXIT_REFUSED
    if dynamodb is None:
        import boto3

        dynamodb = boto3.session.Session(region_name=args.region).resource("dynamodb")

    print(f"{'EXECUTE' if args.execute else 'DRY RUN'} stage={args.stage}")
    tables = [
        (dynamodb.Table(name), name, keys)
        for name, (_, keys) in zip(target_tables(args.stage), TARGETS)
    ]
    for table, name, keys in tables:
        if not _key_schema_matches(table, keys):
            print(f"refusing: {name} key schema is not {keys}", file=sys.stderr)
            return EXIT_REFUSED

    results = [_process(t, n, k, args.execute) for t, n, k in tables]
    if any(r.remaining for r in results):
        return EXIT_REMAINING
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
