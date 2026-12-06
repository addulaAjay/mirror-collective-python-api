"""Copy TestFlight testers from production to staging (plan D4).

Reads production, writes staging only. Every table and bucket write goes
through SafeTarget, and the target Cognito pool must be named for the target
stage, so a mistyped argument cannot write to production.

Flow:
  1. Validate the pools, and every tester against the prod pool (the email
     must own prod_sub).
  2. Read their items. Drop items DynamoDB TTL would delete anyway, and strip
     the recipient from echoes prod has not released yet, so staging's release
     job can never re-send them. Check links to prod users who are NOT
     migrating. Any blocked tester aborts an --execute run before any write.
  3. (execute) Create each staging user, CONFIRMED with a verified email and
     a random password. Testers set their own with "Forgot password".
  4. (execute) Re-key items (old sub -> new sub, prod bucket -> staging
     bucket) and write them only if absent. Copy, re-tag and size-check
     media, then count staging against prod.

Re-running is safe: existing staging users, items and objects are kept.
"""

import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Sequence

from botocore.exceptions import ClientError

from .media import MediaObject, copy_objects, list_objects
from .spec import (
    COPY_TABLES,
    TRANSCODED_PREFIX,
    USER_MEDIA_PREFIXES,
    SafeTarget,
    TableSpec,
    stage_name,
)
from .transform import (
    ForeignLinkError,
    hold_unreleased_echo,
    is_expired,
    remove_foreign_links,
    rewrite,
)

MESSAGES_KEY = "DYNAMODB_MESSAGES_TABLE"
CONVERSATIONS_KEY = "DYNAMODB_CONVERSATIONS_TABLE"
ECHOES_KEY = "DYNAMODB_ECHOES_TABLE"
BUCKET_KEY = "ECHO_MEDIA_BUCKET"
COPIED_ATTRIBUTES = ("email", "given_name", "family_name", "name")
COUNT_ATTEMPTS = 6  # GSI reads are eventually consistent; retry low counts
COUNT_RETRY_SECONDS = 2.0


@dataclass(frozen=True)
class Tester:
    __test__ = False  # not a pytest class

    email: str
    prod_sub: str


@dataclass(frozen=True)
class Context:
    dynamodb: Any  # boto3 DynamoDB resource
    s3: Any  # boto3 S3 client
    cognito: Any  # boto3 cognito-idp client
    source_stage: str
    target_stage: str
    source_pool_id: str
    target_pool_id: str
    sleep: Callable[[float], None] = time.sleep


@dataclass
class TableCount:
    source: int
    target: int = 0
    written: int = 0
    expired: int = 0  # TTL already passed in prod; not copied


@dataclass
class UserReport:
    email: str
    old_sub: str
    new_sub: Optional[str] = None
    created: bool = False
    blocked: Optional[str] = None
    tables: Dict[str, TableCount] = field(default_factory=dict)
    dropped_links: List[str] = field(default_factory=list)
    held_echoes: List[str] = field(default_factory=list)
    s3_planned: int = 0
    s3_copied: int = 0
    s3_verified: int = 0
    s3_mismatched: List[str] = field(default_factory=list)


@dataclass
class Report:
    execute: bool
    users: List[UserReport]


@dataclass
class _Plan:
    tester: Tester
    attributes: Dict[str, str]
    items: Dict[str, List[dict]]  # table key -> prod items, prepared to copy
    expired: Dict[str, int]
    held_echoes: List[str]
    media: List[MediaObject]


# ---------------------------------------------------------------- entry point


def migrate(testers: Sequence[Tester], ctx: Context, execute: bool) -> Report:
    guard = SafeTarget(ctx.target_stage)
    _check_pools(ctx)
    _reject_duplicates(testers)
    attributes = {t.email: _prod_attributes(ctx, t) for t in testers}

    foreign = _all_prod_subs(ctx) - frozenset(t.prod_sub for t in testers)
    plans = [_plan(ctx, t, attributes[t.email]) for t in testers]
    reports = [_check(plan, foreign) for plan in plans]

    if not execute:
        return Report(execute=False, users=reports)
    blocked = [r.email for r in reports if r.blocked]
    if blocked:
        raise RuntimeError(f"blocked testers, nothing written: {blocked}")

    for plan, report in zip(plans, reports):
        report.new_sub, report.created = _ensure_target_user(ctx, plan)

    replacements = {r.old_sub: r.new_sub for r in reports if r.new_sub}
    replacements[stage_name(BUCKET_KEY, ctx.source_stage)] = stage_name(
        BUCKET_KEY, ctx.target_stage
    )
    for plan, report in zip(plans, reports):
        _write_items(ctx, guard, plan, report, replacements, foreign)
        _copy_media(ctx, guard, plan, report, replacements)
        _count_target(ctx, plan, report, replacements)
    return Report(execute=True, users=reports)


# ------------------------------------------------------------------ validate


def _check_pools(ctx: Context) -> None:
    if ctx.source_stage == ctx.target_stage:
        raise ValueError("source and target stages must differ")
    if ctx.source_pool_id == ctx.target_pool_id:
        raise ValueError("source and target pools must differ")
    name = ctx.cognito.describe_user_pool(UserPoolId=ctx.target_pool_id)["UserPool"][
        "Name"
    ]
    if ctx.target_stage not in name or "prod" in name.lower():
        raise PermissionError(
            f"target pool {ctx.target_pool_id} is named {name!r}, "
            f"not a {ctx.target_stage!r} pool"
        )


def _reject_duplicates(testers: Sequence[Tester]) -> None:
    emails = [t.email.strip().lower() for t in testers]
    repeated = sorted({e for e in emails if emails.count(e) > 1})
    if repeated:
        raise ValueError(f"tester listed more than once: {repeated}")


def _prod_attributes(ctx: Context, tester: Tester) -> Dict[str, str]:
    try:
        user = ctx.cognito.admin_get_user(
            UserPoolId=ctx.source_pool_id, Username=tester.email
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "UserNotFoundException":
            raise ValueError(f"{tester.email} does not match a prod account")
        raise
    attrs = {a["Name"]: a["Value"] for a in user["UserAttributes"]}
    if attrs.get("sub") != tester.prod_sub:
        raise ValueError(f"{tester.email} does not match prod_sub {tester.prod_sub}")
    return {k: attrs[k] for k in COPIED_ATTRIBUTES if attrs.get(k)}


def _all_prod_subs(ctx: Context) -> FrozenSet[str]:
    subs: set = set()
    kwargs: Dict[str, Any] = {"UserPoolId": ctx.source_pool_id}
    while True:
        page = ctx.cognito.list_users(**kwargs)
        for user in page["Users"]:
            subs.update(a["Value"] for a in user["Attributes"] if a["Name"] == "sub")
        if not page.get("PaginationToken"):
            return frozenset(subs)
        kwargs["PaginationToken"] = page["PaginationToken"]


# ----------------------------------------------------------------- read prod


def _plan(ctx: Context, tester: Tester, attributes: Dict[str, str]) -> _Plan:
    raw = {spec.key: _user_items(ctx, spec, tester.prod_sub) for spec in COPY_TABLES}
    messages = _table(ctx, MESSAGES_KEY, ctx.source_stage)
    raw[MESSAGES_KEY] = [
        msg
        for conv in raw[CONVERSATIONS_KEY]
        for msg in _query(messages, "conversation_id", conv["conversation_id"])
    ]

    now = int(time.time())
    items = {k: [i for i in v if not is_expired(i, now)] for k, v in raw.items()}
    expired = {k: len(raw[k]) - len(items[k]) for k in raw}

    echoes, held = [], []
    for echo in items[ECHOES_KEY]:
        kept, was_held = hold_unreleased_echo(echo)
        echoes.append(kept)
        if was_held:
            held.append(echo["echo_id"])
    items[ECHOES_KEY] = echoes

    prefixes = [p.format(sub=tester.prod_sub) for p in USER_MEDIA_PREFIXES]
    prefixes += [TRANSCODED_PREFIX.format(echo_id=e["echo_id"]) for e in echoes]
    media = list_objects(ctx.s3, stage_name(BUCKET_KEY, ctx.source_stage), prefixes)
    return _Plan(tester, attributes, items, expired, held, media)


def _user_items(ctx: Context, spec: TableSpec, sub: str) -> List[dict]:
    table = _table(ctx, spec.key, ctx.source_stage)
    found = _query(table, "user_id", sub, spec.index)
    if spec.index is None:
        return found
    # Re-read from the base table so a partial GSI projection can't lose data;
    # a row deleted since the GSI read is simply gone.
    names = [k["AttributeName"] for k in table.key_schema]
    rows = [
        table.get_item(Key={n: i[n] for n in names}, ConsistentRead=True).get("Item")
        for i in found
    ]
    return [r for r in rows if r]


def _query(table: Any, attr: str, value: str, index: Optional[str] = None):
    kwargs: Dict[str, Any] = {
        "KeyConditionExpression": "#k = :v",
        "ExpressionAttributeNames": {"#k": attr},
        "ExpressionAttributeValues": {":v": value},
    }
    if index:
        kwargs["IndexName"] = index
    else:
        kwargs["ConsistentRead"] = True  # GSIs can't; base tables can
    items: List[dict] = []
    while True:
        page = table.query(**kwargs)
        items.extend(page["Items"])
        if "LastEvaluatedKey" not in page:
            return items
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def _check(plan: _Plan, foreign: FrozenSet[str]) -> UserReport:
    report = UserReport(email=plan.tester.email, old_sub=plan.tester.prod_sub)
    report.tables = {
        k: TableCount(source=len(v), expired=plan.expired[k])
        for k, v in plan.items.items()
    }
    report.held_echoes = list(plan.held_echoes)
    report.s3_planned = len(plan.media)
    try:
        for key, items in plan.items.items():
            for item in items:
                _, dropped = remove_foreign_links(item, foreign)
                report.dropped_links += [f"{key}: {path}" for path in dropped]
    except ForeignLinkError as exc:
        report.blocked = f"{key}: {exc}"
    return report


# -------------------------------------------------------------- write staging


def _ensure_target_user(ctx: Context, plan: _Plan):
    email = plan.tester.email
    existing = _target_sub(ctx, email)
    if existing:
        return existing, False
    attrs = [{"Name": k, "Value": v} for k, v in plan.attributes.items()]
    attrs.append({"Name": "email_verified", "Value": "true"})
    ctx.cognito.admin_create_user(
        UserPoolId=ctx.target_pool_id,
        Username=email,
        UserAttributes=attrs,
        MessageAction="SUPPRESS",
    )
    # Unknown to anyone: the tester sets their own via "Forgot password".
    ctx.cognito.admin_set_user_password(
        UserPoolId=ctx.target_pool_id,
        Username=email,
        Password=f"{secrets.token_urlsafe(32)}Aa1!",
        Permanent=True,
    )
    return _target_sub(ctx, email), True


def _target_sub(ctx: Context, email: str) -> Optional[str]:
    try:
        user = ctx.cognito.admin_get_user(UserPoolId=ctx.target_pool_id, Username=email)
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "UserNotFoundException":
            return None
        raise
    return next(a["Value"] for a in user["UserAttributes"] if a["Name"] == "sub")


def _write_items(ctx, guard, plan, report, replacements, foreign) -> None:
    for key, items in plan.items.items():
        table = ctx.dynamodb.Table(guard.check(stage_name(key, ctx.target_stage)))
        hash_key = next(
            k["AttributeName"] for k in table.key_schema if k["KeyType"] == "HASH"
        )
        for item in items:
            stripped, _ = remove_foreign_links(item, foreign)
            report.tables[key].written += _put_if_absent(
                table, rewrite(stripped, replacements), hash_key
            )


def _put_if_absent(table: Any, item: dict, hash_key: str) -> int:
    try:
        table.put_item(
            Item=item,
            ConditionExpression="attribute_not_exists(#h)",
            ExpressionAttributeNames={"#h": hash_key},
        )
        return 1
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return 0
        raise


def _copy_media(ctx, guard, plan, report, replacements) -> None:
    result = copy_objects(
        ctx.s3,
        stage_name(BUCKET_KEY, ctx.source_stage),
        guard.check(stage_name(BUCKET_KEY, ctx.target_stage)),
        plan.media,
        replacements,
    )
    report.s3_copied = result.copied
    report.s3_verified = result.verified
    report.s3_mismatched = result.mismatched


def _count_target(ctx, plan, report, replacements) -> None:
    for attempt in range(COUNT_ATTEMPTS):
        _count_once(ctx, plan, report, replacements)
        if all(t.target >= t.source for t in report.tables.values()):
            return
        if attempt < COUNT_ATTEMPTS - 1:
            ctx.sleep(COUNT_RETRY_SECONDS)


def _count_once(ctx, plan, report, replacements) -> None:
    for spec in COPY_TABLES:
        table = _table(ctx, spec.key, ctx.target_stage)
        report.tables[spec.key].target = len(
            _query(table, "user_id", report.new_sub, spec.index)
        )
    messages = _table(ctx, MESSAGES_KEY, ctx.target_stage)
    report.tables[MESSAGES_KEY].target = sum(
        len(
            _query(
                messages, "conversation_id", rewrite(c["conversation_id"], replacements)
            )
        )
        for c in plan.items[CONVERSATIONS_KEY]
    )


def _table(ctx: Context, key: str, stage: str) -> Any:
    return ctx.dynamodb.Table(stage_name(key, stage))
