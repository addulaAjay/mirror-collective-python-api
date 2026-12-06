"""Operator CLI for the tester migration. Dry run unless --execute is given.

    python -m scripts.tester_migration --testers testers.csv \\
        --source-pool us-east-1_znOU6WKkN --target-pool us-east-1_zHoxJodaW

testers.csv has one ``email,prod_sub`` per line (``#`` lines are ignored).
Prints a JSON report; exits non-zero if any tester is blocked or any table's
staging has fewer rows or media objects than production after --execute.
"""

import argparse
import csv
import json
import sys
from dataclasses import asdict
from pathlib import Path
from typing import List

import boto3

from .migrate import Context, Report, Tester, migrate


def _read_testers(path: Path) -> List[Tester]:
    rows = [r for r in csv.reader(path.read_text().splitlines()) if r and r[0].strip()]
    rows = [r for r in rows if not r[0].lstrip().startswith("#")]
    bad = [r for r in rows if len(r) != 2 or not all(c.strip() for c in r)]
    if bad:
        raise SystemExit(f"expected 'email,prod_sub' on every line, got: {bad}")
    return [Tester(email=e.strip(), prod_sub=s.strip()) for e, s in rows]


def _failed(report: Report) -> bool:
    """Blocked testers, rows missing in staging, or media missing/mismatched."""
    if any(u.blocked for u in report.users):
        return True
    if not report.execute:
        return False
    return any(
        any(t.target < t.source for t in u.tables.values())
        or u.s3_mismatched
        or u.s3_verified < u.s3_planned
        for u in report.users
    )


def main(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--testers", type=Path, required=True)
    parser.add_argument("--source-pool", required=True)
    parser.add_argument("--target-pool", required=True)
    parser.add_argument("--source-stage", default="production-v2")
    parser.add_argument("--target-stage", default="staging")
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args(argv)

    session = boto3.session.Session(region_name=args.region)
    ctx = Context(
        dynamodb=session.resource("dynamodb"),
        s3=session.client("s3"),
        cognito=session.client("cognito-idp"),
        source_stage=args.source_stage,
        target_stage=args.target_stage,
        source_pool_id=args.source_pool,
        target_pool_id=args.target_pool,
    )
    report = migrate(_read_testers(args.testers), ctx, execute=args.execute)
    print(json.dumps(asdict(report), indent=2, default=str))
    return 1 if _failed(report) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
