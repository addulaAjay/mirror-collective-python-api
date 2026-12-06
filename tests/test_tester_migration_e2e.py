"""End-to-end tester migration against moto, with tables built from serverless.yml.

Covers: dry run writes nothing; execute creates a CONFIRMED staging user and
copies + re-keys data and media; skipped tables stay behind; links to a real
(non-migrating) user are dropped; production is byte-for-byte unchanged; a
re-run is a no-op.
"""

import copy
import dataclasses
from pathlib import Path

import boto3
import pytest
import yaml
from moto import mock_aws

from scripts.tester_migration.migrate import Context, Tester, migrate
from scripts.tester_migration.spec import stage_name

SERVERLESS_YML = Path(__file__).resolve().parent.parent / "serverless.yml"
REGION = "us-east-1"
SRC, DST = "production-v2", "staging"
PROD_BUCKET = stage_name("ECHO_MEDIA_BUCKET", SRC)
STAGING_BUCKET = stage_name("ECHO_MEDIA_BUCKET", DST)


class _Loader(yaml.SafeLoader):
    pass


_Loader.add_multi_constructor("!", lambda loader, suffix, node: None)


def _table_key(table_name: str, names: dict) -> str:
    """Map a TableName (either form used in serverless.yml) to its names key."""
    if "custom.names." in table_name:
        return table_name.split("custom.names.")[1].rstrip("}")
    return next(k for k, v in names.items() if v == table_name)


def _create_tables(ddb) -> None:
    doc = yaml.load(SERVERLESS_YML.read_text(), Loader=_Loader)
    names = doc["custom"]["names"]
    for res in doc["resources"]["Resources"].values():
        if res.get("Type") != "AWS::DynamoDB::Table":
            continue
        props = res["Properties"]
        key = _table_key(props["TableName"], names)
        for stage in (SRC, DST):
            kwargs = {
                "TableName": stage_name(key, stage),
                "KeySchema": props["KeySchema"],
                "AttributeDefinitions": props["AttributeDefinitions"],
                "BillingMode": "PAY_PER_REQUEST",
            }
            if props.get("GlobalSecondaryIndexes"):
                kwargs["GlobalSecondaryIndexes"] = props["GlobalSecondaryIndexes"]
            ddb.create_table(**kwargs)


def _pool(cognito, name: str) -> str:
    return cognito.create_user_pool(PoolName=name, UsernameAttributes=["email"])[
        "UserPool"
    ]["Id"]


def _prod_user(cognito, pool: str, email: str) -> str:
    user = cognito.admin_create_user(
        UserPoolId=pool,
        Username=email,
        UserAttributes=[
            {"Name": "email", "Value": email},
            {"Name": "email_verified", "Value": "true"},
            {"Name": "given_name", "Value": "Tess"},
        ],
        MessageAction="SUPPRESS",
    )["User"]
    return next(a["Value"] for a in user["Attributes"] if a["Name"] == "sub")


def _snapshot(ddb_res, s3) -> dict:
    """Everything in production, to prove the migration never writes there."""
    out = {}
    for t in ddb_res.tables.all():
        if t.name.endswith(SRC) or t.name.endswith(f"{SRC}-v2"):
            out[t.name] = sorted(t.scan()["Items"], key=repr)
    out["s3"] = sorted(
        o["Key"] for o in s3.list_objects_v2(Bucket=PROD_BUCKET).get("Contents", [])
    )
    return out


@pytest.fixture
def world():
    with mock_aws():
        # Own session: tests/conftest.py patches the module-level boto3.client.
        session = boto3.session.Session(region_name=REGION)
        ddb = session.client("dynamodb")
        ddb_res = session.resource("dynamodb")
        s3 = session.client("s3")
        cognito = session.client("cognito-idp")
        _create_tables(ddb)
        for b in (PROD_BUCKET, STAGING_BUCKET):
            s3.create_bucket(Bucket=b)

        prod_pool, staging_pool = _pool(cognito, "prod"), _pool(cognito, "staging")
        tester = _prod_user(cognito, prod_pool, "tester@example.com")
        real = _prod_user(cognito, prod_pool, "real@example.com")

        t = lambda key: ddb_res.Table(stage_name(key, SRC))  # noqa: E731
        media = f"https://{PROD_BUCKET}.s3.amazonaws.com/echoes/{tester}/e1/a.mp4"
        t("DYNAMODB_USERS_TABLE").put_item(
            Item={"user_id": tester, "email": "tester@example.com"}
        )
        t("DYNAMODB_USERS_TABLE").put_item(
            Item={"user_id": real, "email": "real@example.com"}
        )
        t("DYNAMODB_ECHOES_TABLE").put_item(
            Item={
                "echo_id": "e1",
                "user_id": tester,
                "status": "RELEASED",
                "media_url": media,
                "recipient_id": "r1",
            }
        )
        # Unreleased and addressed: staging's release job must never send it.
        t("DYNAMODB_ECHOES_TABLE").put_item(
            Item={
                "echo_id": "e2",
                "user_id": tester,
                "status": "DRAFT",
                "release_date": "2000-01-01T00:00:00Z",
                "recipient_id": "r1",
                "recipient": {"name": "Mom"},
            }
        )
        t("DYNAMODB_USERS_TABLE").update_item(
            Key={"user_id": tester},
            UpdateExpression="SET profile_image_url = :u",
            ExpressionAttributeValues={
                ":u": f"https://{PROD_BUCKET}.s3.amazonaws.com/"
                f"user_profiles/{tester}/me.jpg"
            },
        )
        t("DYNAMODB_REFLECTION_SESSIONS_TABLE").put_item(
            Item={"session_id": "gone", "user_id": tester, "created_at": "1", "ttl": 1}
        )
        t("DYNAMODB_RECIPIENTS_TABLE").put_item(
            Item={"recipient_id": "r1", "user_id": tester, "recipient_user_id": real}
        )
        t("DYNAMODB_CONVERSATIONS_TABLE").put_item(
            Item={"conversation_id": "c1", "user_id": tester, "last_message_at": "1"}
        )
        for ts in ("1", "2"):
            t("DYNAMODB_MESSAGES_TABLE").put_item(
                Item={"conversation_id": "c1", "timestamp": ts, "role": "user"}
            )
        t("DYNAMODB_DEVICE_TOKENS_TABLE").put_item(
            Item={"user_id": tester, "device_token": "tok"}
        )
        t("DYNAMODB_SUBSCRIPTIONS_TABLE").put_item(
            Item={"user_id": tester, "subscription_id": "s1"}
        )
        for key in (
            f"echoes/{tester}/e1/a.mp4",
            f"profiles/{tester}/p.jpg",
            f"user_profiles/{tester}/me.jpg",
            "transcoded/e1/a.mp4",
            f"echoes/{real}/x/b.mp4",
        ):
            s3.put_object(
                Bucket=PROD_BUCKET, Key=key, Body=b"x", Tagging=f"user_id={tester}"
            )

        ctx = Context(
            dynamodb=ddb_res,
            s3=s3,
            cognito=cognito,
            source_stage=SRC,
            target_stage=DST,
            source_pool_id=prod_pool,
            target_pool_id=staging_pool,
        )
        yield {
            "ctx": ctx,
            "tester": Tester(email="tester@example.com", prod_sub=tester),
            "real": real,
            "ddb": ddb_res,
            "s3": s3,
            "cognito": cognito,
            "staging_pool": staging_pool,
        }


def _staging_items(world, key):
    return world["ddb"].Table(stage_name(key, DST)).scan()["Items"]


def test_dry_run_writes_nothing(world):
    before = _snapshot(world["ddb"], world["s3"])
    report = migrate([world["tester"]], world["ctx"], execute=False)

    assert report.users[0].new_sub is None
    assert report.users[0].tables["DYNAMODB_ECHOES_TABLE"].source == 2
    assert report.users[0].held_echoes == ["e2"]
    assert report.users[0].tables["DYNAMODB_REFLECTION_SESSIONS_TABLE"].expired == 1
    assert world["cognito"].list_users(UserPoolId=world["staging_pool"])["Users"] == []
    assert _staging_items(world, "DYNAMODB_ECHOES_TABLE") == []
    assert world["s3"].list_objects_v2(Bucket=STAGING_BUCKET).get("KeyCount") == 0
    assert _snapshot(world["ddb"], world["s3"]) == before


def test_execute_migrates_and_never_touches_production(world):
    before = copy.deepcopy(_snapshot(world["ddb"], world["s3"]))
    report = migrate([world["tester"]], world["ctx"], execute=True)
    user = report.users[0]
    new, old = user.new_sub, world["tester"].prod_sub
    assert new and new != old and user.blocked is None

    staged = world["cognito"].admin_get_user(
        UserPoolId=world["staging_pool"], Username="tester@example.com"
    )
    assert staged["UserStatus"] == "CONFIRMED"
    attrs = {a["Name"]: a["Value"] for a in staged["UserAttributes"]}
    assert attrs["email_verified"] == "true" and attrs["given_name"] == "Tess"

    echoes = {e["echo_id"]: e for e in _staging_items(world, "DYNAMODB_ECHOES_TABLE")}
    assert echoes["e1"]["user_id"] == new
    assert echoes["e1"]["media_url"] == (
        f"https://{STAGING_BUCKET}.s3.amazonaws.com/echoes/{new}/e1/a.mp4"
    )
    assert echoes["e1"]["recipient_id"] == "r1"  # released: kept as-is
    assert "recipient_id" not in echoes["e2"] and "recipient" not in echoes["e2"]
    assert user.held_echoes == ["e2"]
    assert _staging_items(world, "DYNAMODB_REFLECTION_SESSIONS_TABLE") == []
    (recipient,) = _staging_items(world, "DYNAMODB_RECIPIENTS_TABLE")
    assert "recipient_user_id" not in recipient  # real user is not in staging
    assert user.dropped_links == ["DYNAMODB_RECIPIENTS_TABLE: recipient_user_id"]
    assert len(_staging_items(world, "DYNAMODB_MESSAGES_TABLE")) == 2
    assert _staging_items(world, "DYNAMODB_DEVICE_TOKENS_TABLE") == []
    assert _staging_items(world, "DYNAMODB_SUBSCRIPTIONS_TABLE") == []
    (staged_user,) = _staging_items(world, "DYNAMODB_USERS_TABLE")
    assert staged_user["email"] == "tester@example.com"
    avatar = staged_user["profile_image_url"].split(".amazonaws.com/")[1]
    assert avatar == f"user_profiles/{new}/me.jpg"
    assert world["s3"].head_object(Bucket=STAGING_BUCKET, Key=avatar)

    keys = sorted(
        o["Key"] for o in world["s3"].list_objects_v2(Bucket=STAGING_BUCKET)["Contents"]
    )
    assert keys == sorted(
        [
            f"echoes/{new}/e1/a.mp4",
            f"profiles/{new}/p.jpg",
            f"user_profiles/{new}/me.jpg",
            "transcoded/e1/a.mp4",
        ]
    )
    tags = world["s3"].get_object_tagging(Bucket=STAGING_BUCKET, Key=keys[0])
    assert tags["TagSet"] == [{"Key": "user_id", "Value": new}]
    assert user.s3_verified == user.s3_planned == 4 and user.s3_mismatched == []
    assert all(t.source == t.target for t in user.tables.values())
    assert _snapshot(world["ddb"], world["s3"]) == before


def test_rerun_is_a_no_op(world):
    first = migrate([world["tester"]], world["ctx"], execute=True).users[0]
    second = migrate([world["tester"]], world["ctx"], execute=True).users[0]
    assert second.new_sub == first.new_sub and second.created is False
    assert all(t.written == 0 for t in second.tables.values())
    assert second.s3_copied == 0
    assert len(_staging_items(world, "DYNAMODB_MESSAGES_TABLE")) == 2


def test_email_must_match_the_prod_account(world):
    wrong = Tester(email="someone-else@example.com", prod_sub=world["real"])
    with pytest.raises(ValueError, match="does not match"):
        migrate([wrong], world["ctx"], execute=False)


def test_duplicate_emails_are_rejected(world):
    t = world["tester"]
    with pytest.raises(ValueError, match="more than once"):
        migrate([t, t], world["ctx"], execute=False)


def test_execute_refuses_when_a_tester_is_blocked(world):
    world["ddb"].Table(stage_name("DYNAMODB_LIFE_ANCHORS_TABLE", SRC)).put_item(
        Item={
            "user_id": world["tester"].prod_sub,
            "anchor_id": "a1",
            "shared_with": world["real"],
        }
    )
    dry = migrate([world["tester"]], world["ctx"], execute=False).users[0]
    assert dry.blocked and "shared_with" in dry.blocked

    with pytest.raises(RuntimeError, match="blocked"):
        migrate([world["tester"]], world["ctx"], execute=True)
    assert world["cognito"].list_users(UserPoolId=world["staging_pool"])["Users"] == []
    assert _staging_items(world, "DYNAMODB_ECHOES_TABLE") == []


def test_refuses_a_target_pool_not_named_for_staging(world):
    other = world["cognito"].create_user_pool(PoolName="User pool - prod2")
    ctx = dataclasses.replace(world["ctx"], target_pool_id=other["UserPool"]["Id"])
    with pytest.raises(PermissionError, match="not a 'staging' pool"):
        migrate([world["tester"]], ctx, execute=True)


def test_refuses_identical_stages_or_pools(world):
    same_pool = dataclasses.replace(
        world["ctx"], target_pool_id=world["ctx"].source_pool_id
    )
    with pytest.raises(ValueError, match="pools must differ"):
        migrate([world["tester"]], same_pool, execute=False)
