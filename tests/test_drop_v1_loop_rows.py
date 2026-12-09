"""Operator script that deletes the V1 quiz-seeded loop rows (issue 4).

Driven against in-memory fake tables only; nothing here touches AWS.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

import pytest

from scripts import drop_v1_loop_rows as drop

STAGE = "production-v2"
TABLE = "mirror-collective-python-api-echo-loop-state-production-v2"


class FakeBatchWriter:
    def __init__(self, table: "FakeTable") -> None:
        self.table = table

    def __enter__(self) -> "FakeBatchWriter":
        self.table.batches += 1
        return self

    def __exit__(self, *exc: Any) -> None:
        return None

    def delete_item(self, Key: Dict[str, Any]) -> None:
        self.table.deleted.append(dict(Key))
        self.table.items = [
            i for i in self.table.items if {k: i[k] for k in Key} != Key
        ]


class FakeTable:
    """Sync boto3 Table shim: paginated scan + batch_writer."""

    def __init__(
        self,
        items: List[Dict[str, Any]],
        key_schema: Optional[List[Tuple[str, str]]] = None,
        page_size: int = 2,
    ) -> None:
        self.items = items
        self.key_schema = [
            {"AttributeName": n, "KeyType": t}
            for n, t in (key_schema or [("user_id", "HASH"), ("loop_id", "RANGE")])
        ]
        self.page_size = page_size
        self.deleted: List[Dict[str, Any]] = []
        self.batches = 0
        self.scans: List[Dict[str, Any]] = []

    def scan(self, **kwargs: Any) -> Dict[str, Any]:
        self.scans.append(kwargs)
        start = int((kwargs.get("ExclusiveStartKey") or {}).get("_i", 0))
        page = self.items[start : start + self.page_size]
        names = kwargs.get("ExpressionAttributeNames", {}).values()
        out: Dict[str, Any] = {
            "Items": [{n: i[n] for n in names} for i in page],
            "Count": len(page),
        }
        if start + self.page_size < len(self.items):
            out["LastEvaluatedKey"] = {"_i": start + self.page_size}
        return out

    def batch_writer(self) -> FakeBatchWriter:
        return FakeBatchWriter(self)


class FakeDynamo:
    def __init__(self, tables: Dict[str, FakeTable]) -> None:
        self.tables = tables
        self.requested: List[str] = []

    def Table(self, name: str) -> FakeTable:  # noqa: N802 — boto3 API
        self.requested.append(name)
        return self.tables[name]


def _rows(n: int) -> List[Dict[str, Any]]:
    families = ["pressure", "overwhelm", "grief"]
    return [
        {
            "user_id": f"u{i // 3}",
            "loop_id": families[i % 3],
            "intensity_score": 0.5,
        }
        for i in range(n)
    ]


def _run(argv: List[str], dynamo: FakeDynamo) -> int:
    return drop.main(argv, dynamodb=dynamo)


def test_targets_the_stage_table_by_registered_name():
    assert drop.target_tables(STAGE) == [TABLE]


def test_dry_run_is_default_counts_and_deletes_nothing(capsys):
    table = FakeTable(_rows(5))
    rc = _run(["--stage", STAGE], FakeDynamo({TABLE: table}))

    assert rc == 0
    assert table.deleted == [] and table.batches == 0
    out = capsys.readouterr().out
    assert f"{TABLE}: 5 rows" in out
    assert "DRY RUN" in out
    # Key-only projection keeps the scan cheap.
    assert set(table.scans[0]["ExpressionAttributeNames"].values()) == {
        "user_id",
        "loop_id",
    }


def test_stage_is_required():
    with pytest.raises(SystemExit):
        _run([], FakeDynamo({}))


def test_execute_without_confirm_refuses():
    table = FakeTable(_rows(4))
    rc = _run(["--stage", STAGE, "--execute"], FakeDynamo({TABLE: table}))
    assert rc == 2
    assert table.deleted == [] and table.scans == []


def test_confirm_must_name_the_stage():
    table = FakeTable(_rows(4))
    rc = _run(
        ["--stage", STAGE, "--execute", "--confirm", "staging"],
        FakeDynamo({TABLE: table}),
    )
    assert rc == 2
    assert table.deleted == []


def test_execute_batch_deletes_every_row_by_key(capsys):
    rows = _rows(7)
    table = FakeTable(list(rows))
    rc = _run(
        ["--stage", STAGE, "--execute", "--confirm", STAGE],
        FakeDynamo({TABLE: table}),
    )

    assert rc == 0
    assert table.items == []
    assert table.deleted == [
        {"user_id": r["user_id"], "loop_id": r["loop_id"]} for r in rows
    ]
    assert table.batches == 1  # one batch_writer; boto3 groups into 25s
    out = capsys.readouterr().out
    assert f"{TABLE}: 7 rows" in out
    assert f"{TABLE}: deleted 7, remaining 0" in out


def test_refuses_table_whose_key_schema_is_not_the_v1_loop_table():
    table = FakeTable(_rows(2), key_schema=[("user_id", "HASH"), ("sk", "RANGE")])
    rc = _run(
        ["--stage", STAGE, "--execute", "--confirm", STAGE],
        FakeDynamo({TABLE: table}),
    )
    assert rc == 2
    assert table.deleted == []


def test_rejects_malformed_stage():
    with pytest.raises(SystemExit):
        _run(["--stage", "prod; rm"], FakeDynamo({}))


def test_nonzero_exit_when_rows_remain_after_delete(capsys):
    class Sticky(FakeTable):
        def batch_writer(self) -> FakeBatchWriter:
            writer = FakeBatchWriter(self)
            writer.delete_item = lambda Key: self.deleted.append(Key)  # type: ignore[method-assign]
            return writer

    table = Sticky(_rows(3))
    rc = _run(
        ["--stage", STAGE, "--execute", "--confirm", STAGE],
        FakeDynamo({TABLE: table}),
    )
    assert rc == 1
    assert "remaining 3" in capsys.readouterr().out


def test_never_targets_rr11_or_chat_tables():
    keys = {k for k, _ in drop.TARGETS}
    assert keys == {"DYNAMODB_ECHO_LOOP_STATE_TABLE"}
