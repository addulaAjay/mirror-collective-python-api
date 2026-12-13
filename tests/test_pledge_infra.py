"""Mirror Pledge V2 infrastructure guards (serverless.yml, ci.yml).

Merging to main deploys staging AND production, and these tables are
Retain with fixed names, so their key schemas are final the moment B1
merges. These tests pin them, the least-privilege IAM, and the rollout flag
wiring (off in production unless PROD_MIRROR_PLEDGE_ENABLED is set).
"""

from pathlib import Path
from typing import Any, Dict, List, Set

import pytest
import yaml

from tests.test_serverless_data_protection import _CfnLoader

ROOT = Path(__file__).resolve().parent.parent
SERVERLESS_YML = ROOT / "serverless.yml"
CI_YML = ROOT / ".github" / "workflows" / "ci.yml"


@pytest.fixture(scope="module")
def template() -> Dict[str, Any]:
    return yaml.load(SERVERLESS_YML.read_text(), Loader=_CfnLoader)


@pytest.fixture(scope="module")
def resources(template) -> Dict[str, Any]:
    return template["resources"]["Resources"]


def _keys(props: Dict[str, Any]) -> List[tuple]:
    return [(k["AttributeName"], k["KeyType"]) for k in props["KeySchema"]]


@pytest.mark.parametrize(
    "logical,name_key,keys",
    [
        (
            "PledgeCyclesTable",
            "DYNAMODB_PLEDGE_CYCLES_TABLE",
            [("cycle_id", "HASH")],
        ),
        (
            "PledgeVotesTable",
            "DYNAMODB_PLEDGE_VOTES_TABLE",
            [("cycle_id", "HASH"), ("user_id", "RANGE")],
        ),
    ],
)
def test_pledge_tables_are_final_and_protected(resources, logical, name_key, keys):
    res = resources[logical]
    props = res["Properties"]
    assert res["Type"] == "AWS::DynamoDB::Table"
    assert res["DeletionPolicy"] == "Retain"
    assert res["UpdateReplacePolicy"] == "Retain"
    assert props["TableName"] == "${self:custom.names." + name_key + "}"
    assert props["BillingMode"] == "PAY_PER_REQUEST"
    assert props["PointInTimeRecoverySpecification"] == {
        "PointInTimeRecoveryEnabled": True
    }
    assert _keys(props) == keys
    assert {
        a["AttributeName"]: a["AttributeType"] for a in props["AttributeDefinitions"]
    } == {name: "S" for name, _ in keys}
    # No GSI: tallies come from the base-table partition.
    assert "GlobalSecondaryIndexes" not in props


def test_table_names_are_registered(template):
    names = template["custom"]["names"]
    assert names["DYNAMODB_PLEDGE_CYCLES_TABLE"] == (
        "${self:service}-pledge-cycles-${self:provider.stage}"
    )
    assert names["DYNAMODB_PLEDGE_VOTES_TABLE"] == (
        "${self:service}-pledge-votes-${self:provider.stage}"
    )


def _actions_on(template, logical: str) -> Set[str]:
    arn = {"Fn::GetAtt": [logical, "Arn"]}
    out: Set[str] = set()
    for st in template["provider"]["iam"]["role"]["statements"]:
        resources = st.get("Resource")
        if not isinstance(resources, list):
            resources = [resources]
        if st.get("Effect") == "Allow" and arn in resources:
            out |= set(st["Action"])
    return out


def test_pledge_iam_is_least_privilege(template):
    # Exactly what the repositories call (tests/test_repository_iam_grants.py
    # proves the "at least"; this pins the "at most").
    assert _actions_on(template, "PledgeCyclesTable") == {
        "dynamodb:GetItem",
        "dynamodb:PutItem",
        "dynamodb:UpdateItem",
        "dynamodb:Scan",
    }
    assert _actions_on(template, "PledgeVotesTable") == {
        "dynamodb:GetItem",
        "dynamodb:PutItem",
        "dynamodb:Query",
        "dynamodb:DeleteItem",
    }


def test_no_transactions_or_index_grants_on_pledge_tables(template):
    for st in template["provider"]["iam"]["role"]["statements"]:
        text = repr(st)
        if "Pledge" in text:
            assert "TransactWriteItems" not in text
            assert "index/*" not in text


def test_flag_defaults_off_in_the_lambda(template):
    env = template["provider"]["environment"]
    assert env["MIRROR_PLEDGE_ENABLED"] == "${env:MIRROR_PLEDGE_ENABLED, 'false'}"


def test_mirrorgpt_memory_flags_stay_on():
    env = yaml.load(SERVERLESS_YML.read_text(), Loader=_CfnLoader)["provider"][
        "environment"
    ]
    assert env["MIRRORGPT_LIFE_ANCHORS"] == "${env:MIRRORGPT_LIFE_ANCHORS, 'true'}"
    assert env["MIRRORGPT_PREFLIGHT_PATTERNS"] == (
        "${env:MIRRORGPT_PREFLIGHT_PATTERNS, 'true'}"
    )


def _ci_flag_values() -> List[str]:
    return [
        line.split(":", 1)[1].strip()
        for line in CI_YML.read_text().splitlines()
        if line.strip().startswith("MIRROR_PLEDGE_ENABLED:")
    ]


def test_ci_defaults_pledge_on_in_staging_and_off_in_prod():
    values = _ci_flag_values()
    assert "${{ vars.STAGING_MIRROR_PLEDGE_ENABLED || 'true' }}" in values
    assert "${{ vars.PROD_MIRROR_PLEDGE_ENABLED }}" in values
    # Nothing else, and in particular no default that turns prod on.
    assert len(values) == 2
