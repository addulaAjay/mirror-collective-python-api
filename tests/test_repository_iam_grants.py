"""Every DynamoDB action a repository uses is granted on its table.

Merging to main deploys production, and IAM is only checked by AWS at call
time: a missing grant surfaces as AccessDenied in prod (for example
``batch_writer`` is BatchWriteItem, which erasure needs). This reads the
repository sources, maps each DynamoDB call to its IAM action, and checks
serverless.yml grants it on that repository's table (and on ``index/*`` for
GSI queries). Batch writes are granted only where code uses them.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any, Dict, List, Set

import pytest
import yaml

from tests.test_serverless_data_protection import _CfnLoader

ROOT = Path(__file__).resolve().parent.parent
SERVERLESS_YML = ROOT / "serverless.yml"
REPO_DIR = ROOT / "src" / "app" / "repositories"

# repositories/<module>.py -> CloudFormation logical id of its table.
REPO_TABLES: Dict[str, str] = {
    "echo_loop_state_repo.py": "EchoLoopStateTable",
    "life_anchor_repo.py": "LifeAnchorsTable",
    "pattern_observation_repo.py": "PatternObservationsTable",
    "pattern_snapshot_repo.py": "PatternSnapshotsTable",
    "pledge_cycle_repo.py": "PledgeCyclesTable",
    "pledge_vote_repo.py": "PledgeVotesTable",
    "practice_completion_repo.py": "PracticeCompletionsTable",
    "practice_record_repo.py": "PracticeRecordsTable",
    "reflection_session_repo.py": "ReflectionSessionsTable",
    "user_personalization_repo.py": "UserPersonalizationTable",
}

# boto3 Table / client method -> IAM action.
CALL_ACTIONS: Dict[str, str] = {
    "query": "dynamodb:Query",
    "scan": "dynamodb:Scan",
    "get_item": "dynamodb:GetItem",
    "put_item": "dynamodb:PutItem",
    "update_item": "dynamodb:UpdateItem",
    "delete_item": "dynamodb:DeleteItem",
    "batch_writer": "dynamodb:BatchWriteItem",
    "batch_write_item": "dynamodb:BatchWriteItem",
    "batch_get_item": "dynamodb:BatchGetItem",
    "transact_write_items": "dynamodb:TransactWriteItems",
    "transact_get_items": "dynamodb:TransactGetItems",
}

BATCH_WRITE = "dynamodb:BatchWriteItem"


def _method_actions(tree: ast.AST) -> Dict[str, Set[str]]:
    """function name -> DynamoDB actions its body calls directly."""
    out: Dict[str, Set[str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out[node.name] = {
                CALL_ACTIONS[call.func.attr]
                for call in ast.walk(node)
                if isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and call.func.attr in CALL_ACTIONS
            }
    return out


def _self_calls(tree: ast.AST) -> Set[str]:
    return {
        call.func.attr
        for call in ast.walk(tree)
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and isinstance(call.func.value, ast.Name)
        and call.func.value.id == "self"
    }


def _uses_index(tree: ast.AST) -> bool:
    return any(
        isinstance(node, ast.keyword) and node.arg == "IndexName"
        for node in ast.walk(tree)
    ) or any(
        isinstance(node, ast.Constant) and node.value == "IndexName"
        for node in ast.walk(tree)
    )


def _base_actions() -> Dict[str, Set[str]]:
    return _method_actions(ast.parse((REPO_DIR / "_base.py").read_text()))


def used_actions(module: str) -> Set[str]:
    """Actions ``module`` uses, including through ``_RepoBase`` helpers."""
    tree = ast.parse((REPO_DIR / module).read_text())
    actions: Set[str] = set().union(*_method_actions(tree).values())
    base = _base_actions()
    for name in _self_calls(tree):
        actions |= base.get(name, set())
    return actions


@pytest.fixture(scope="module")
def template() -> Dict[str, Any]:
    return yaml.load(SERVERLESS_YML.read_text(), Loader=_CfnLoader)


def _granted(template) -> Dict[str, List[Any]]:
    by_action: Dict[str, List[Any]] = {}
    for st in template["provider"]["iam"]["role"]["statements"]:
        if st.get("Effect") != "Allow":
            continue
        for action in st["Action"]:
            by_action.setdefault(action, []).extend(st["Resource"])
    return by_action


def _arn(table: str) -> Dict[str, Any]:
    return {"Fn::GetAtt": [table, "Arn"]}


def _index_arn(table: str) -> Dict[str, Any]:
    return {"Fn::Join": ["/", [_arn(table), "index/*"]]}


def test_every_repository_is_mapped_to_its_table():
    modules = {p.name for p in REPO_DIR.glob("*_repo.py")}
    assert modules == set(REPO_TABLES), "map new repositories in REPO_TABLES"


def test_the_scanner_sees_batch_writer():
    # Guard the scanner itself: B4's erase path uses batch_writer.
    assert BATCH_WRITE in used_actions("pattern_observation_repo.py")


@pytest.mark.parametrize("module,table", sorted(REPO_TABLES.items()))
def test_every_used_action_is_granted_on_the_table(template, module, table):
    granted = _granted(template)
    missing = [
        a for a in sorted(used_actions(module)) if _arn(table) not in granted.get(a, [])
    ]
    assert not missing, f"{module} uses {missing} on {table} without an IAM grant"


@pytest.mark.parametrize("module,table", sorted(REPO_TABLES.items()))
def test_gsi_queries_are_granted_on_the_indexes(template, module, table):
    if not _uses_index(ast.parse((REPO_DIR / module).read_text())):
        pytest.skip("no GSI query")
    assert _index_arn(table) in _granted(template)["dynamodb:Query"]


def test_batch_writes_are_granted_only_where_code_uses_them(template):
    users = sorted(
        table
        for module, table in REPO_TABLES.items()
        if BATCH_WRITE in used_actions(module)
    )
    granted = _granted(template).get(BATCH_WRITE, [])
    granted_tables = sorted(
        t for t in set(REPO_TABLES.values()) for r in granted if r == _arn(t)
    )
    # Each table granted once, and only the tables whose code batch-writes.
    assert granted_tables == users


def test_conversation_delete_can_batch_delete_messages(template):
    # DynamoDBService.delete_conversation batch-deletes the conversation's
    # messages. It lives outside repositories/, so the scanner above does not
    # see it; without this grant the delete fails with AccessDenied in prod.
    service = (REPO_DIR.parent / "services" / "dynamodb_service.py").read_text()
    assert "messages_table.batch_writer()" in service
    assert _arn("MessagesTable") in _granted(template).get(BATCH_WRITE, [])


# Batch-writers outside repositories/ (the scanner above only reads repos).
SERVICE_BATCH_WRITE_TABLES = ("MessagesTable",)  # DynamoDBService.delete_conversation


def test_batch_write_resources_are_exactly_the_batch_writers(template):
    # Exact list, no duplicates: an extra table (e.g. UsersTable) or a
    # repeated entry fails, not just a missing one.
    granted = _granted(template).get(BATCH_WRITE, [])
    expected = sorted(
        {t for m, t in REPO_TABLES.items() if BATCH_WRITE in used_actions(m)}
        | set(SERVICE_BATCH_WRITE_TABLES)
    )
    assert len(granted) == len(expected), f"duplicate or extra grant: {granted}"
    assert sorted(r["Fn::GetAtt"][0] for r in granted) == expected
