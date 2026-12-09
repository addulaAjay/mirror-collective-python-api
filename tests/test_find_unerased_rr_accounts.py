"""Backfill finder for accounts deleted before the erasure cascade (M2b).

Accounts deleted before #194 left Reflection Room rows behind. The script
finds owner ids in the Reflection Room tables whose Cognito user no longer
exists (read-only), and in a separately guarded mode only enqueues erasure
jobs on the existing account-erasure queue. All AWS clients are fakes here.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List

import pytest

from scripts import find_unerased_rr_accounts as finder
from src.app.services.account_erasure import ErasureMessage

STAGE = "production-v2"
SVC = "mirror-collective-python-api"
POOL = "us-east-1_pool"


def _name(suffix: str) -> str:
    return f"{SVC}-{suffix}-{STAGE}"


class ReadOnlyTable:
    """A scan-only table. Any other call (put/delete/batch) fails the test."""

    def __init__(self, rows: Iterable[Dict[str, Any]], page_size: int = 2):
        self._rows = list(rows)
        self._page_size = page_size
        self.scans: List[Dict[str, Any]] = []

    def scan(self, **kwargs: Any) -> Dict[str, Any]:
        self.scans.append(kwargs)
        start = kwargs.get("ExclusiveStartKey", {}).get("i", 0)
        attrs = list(kwargs.get("ExpressionAttributeNames", {}).values())
        page = self._rows[start : start + self._page_size]
        out: Dict[str, Any] = {
            "Items": [{a: r[a] for a in attrs if a in r} for r in page]
        }
        if start + self._page_size < len(self._rows):
            out["LastEvaluatedKey"] = {"i": start + self._page_size}
        return out

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"finder must only scan, called {name}")


class FakeDynamo:
    def __init__(self, tables: Dict[str, ReadOnlyTable]):
        self.tables = tables

    def Table(self, name: str) -> ReadOnlyTable:  # noqa: N802 — boto3 API
        return self.tables.setdefault(name, ReadOnlyTable([]))


class FakeCognito:
    def __init__(self, subs: Iterable[str], page_size: int = 2):
        self._subs = list(subs)
        self._page_size = page_size
        self.calls: List[Dict[str, Any]] = []

    def list_users(self, **kwargs: Any) -> Dict[str, Any]:
        self.calls.append(kwargs)
        assert kwargs["UserPoolId"] == POOL
        start = int(kwargs.get("PaginationToken") or 0)
        page = self._subs[start : start + self._page_size]
        out: Dict[str, Any] = {
            "Users": [{"Attributes": [{"Name": "sub", "Value": s}]} for s in page]
        }
        if start + self._page_size < len(self._subs):
            out["PaginationToken"] = str(start + self._page_size)
        return out

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"finder must only list users, called {name}")


class FakeSqs:
    def __init__(self) -> None:
        self.sent: List[Dict[str, Any]] = []

    def get_queue_url(self, QueueName: str) -> Dict[str, str]:  # noqa: N803
        return {"QueueUrl": f"https://sqs/{QueueName}"}

    def send_message(self, **kwargs: Any) -> Dict[str, str]:
        self.sent.append(kwargs)
        return {"MessageId": str(len(self.sent))}


def _world(live: Iterable[str] = ("live1", "live2", "live3")) -> Dict[str, Any]:
    tables = {
        _name("pattern-observations"): ReadOnlyTable(
            [
                {"user_id": "gone1", "sk": "src#a#obs#x"},
                {"user_id": "gone1", "sk": "src#a#source"},
                {"user_id": "live1", "sk": "src#a#obs#x"},
                # Erased by the cascade: only the marker is left. Not a target.
                {"user_id": "erased1", "sk": "~erased"},
                # Marker written but rows left (a failed job): still a target.
                {"user_id": "gone3", "sk": "~erased"},
                {"user_id": "gone3", "sk": "src#b#source"},
            ]
        ),
        _name("pattern-snapshots"): ReadOnlyTable(
            [{"user_id": "gone1", "sk": "current"}, {"user_id": "live2", "sk": "x"}]
        ),
        _name("practice-records"): ReadOnlyTable([{"user_id": "gone2", "sk": "r"}]),
        _name("practice-completions"): ReadOnlyTable(
            [{"user_id": "live3", "completion_id": "c"}]
        ),
        _name("user-personalization"): ReadOnlyTable([{"user_id": "gone2"}]),
        _name("echo-loop-state"): ReadOnlyTable([{"user_id": "gone1", "loop_id": "b"}]),
        _name("reflection-sessions"): ReadOnlyTable(
            [
                {"session_id": "s1", "user_id": "gone2"},
                {"session_id": "s2"},  # no owner attribute: ignored
            ]
        ),
    }
    return {
        "dynamodb": FakeDynamo(tables),
        "cognito": FakeCognito(live),
        "sqs": FakeSqs(),
    }


def _run(argv: List[str], world: Dict[str, Any]) -> int:
    return finder.main(argv, **world)


BASE = ["--stage", STAGE, "--user-pool-id", POOL]


# ── find (read-only) ─────────────────────────────────────────────────────


def test_dry_run_lists_orphaned_owners_with_counts_per_table(capsys):
    world = _world()

    assert _run(BASE, world) == finder.EXIT_OK

    out = capsys.readouterr().out
    assert "DRY RUN" in out
    assert "orphaned owners: 3" in out
    for uid in ("gone1", "gone2", "gone3"):
        assert uid in out
    for uid in ("live1", "live2", "live3", "erased1"):
        assert uid not in out
    assert f"{_name('pattern-observations')}: 3 rows, 2 owners" in out
    assert f"{_name('reflection-sessions')}: 1 rows, 1 owners" in out
    assert world["sqs"].sent == []


def test_find_returns_counts_per_table_per_owner():
    world = _world()
    found = finder.find_orphans(
        world["dynamodb"], world["cognito"], stage=STAGE, pool_id=POOL
    )

    assert set(found.owners) == {"gone1", "gone2", "gone3"}
    assert found.owners["gone1"] == {
        "DYNAMODB_PATTERN_OBSERVATIONS_TABLE": 2,
        "DYNAMODB_PATTERN_SNAPSHOTS_TABLE": 1,
        "DYNAMODB_ECHO_LOOP_STATE_TABLE": 1,
    }
    assert found.live_users == 3
    assert found.total_owners == 7 - 1  # erased1 has only its marker


def test_every_reflection_room_table_is_scanned_and_paged():
    world = _world()
    _run(BASE, world)

    tables = world["dynamodb"].tables
    # No table beyond the seven Reflection Room ones, and every one scanned.
    assert len(tables) == 7
    assert all(t.scans for t in tables.values())
    # 6 rows at 2 per page: three scan pages, each continuing the last.
    obs = tables[_name("pattern-observations")]
    assert len(obs.scans) == 3
    assert obs.scans[1]["ExclusiveStartKey"] == {"i": 2}


def test_cognito_users_are_paged():
    world = _world(live=["live1", "live2", "live3", "x", "y"])
    _run(BASE, world)

    calls = world["cognito"].calls
    assert len(calls) == 3
    assert calls[1]["PaginationToken"] == "2"


def test_output_file_holds_the_ids_one_per_line(tmp_path):
    out = tmp_path / "ids.txt"

    assert _run(BASE + ["--output", str(out)], _world()) == finder.EXIT_OK

    assert out.read_text().split() == ["gone1", "gone2", "gone3"]


def test_stage_is_required(capsys):
    with pytest.raises(SystemExit):
        _run(["--user-pool-id", POOL], _world())


@pytest.mark.parametrize("stage", ["Prod", "a", "prod;rm", ""])
def test_malformed_stage_is_rejected(stage):
    with pytest.raises(SystemExit):
        _run(["--stage", stage, "--user-pool-id", POOL], _world())


def test_empty_pool_is_refused_even_in_a_dry_run(capsys):
    # A wrong or empty pool would make every owner look deleted.
    assert _run(BASE, _world(live=[])) == finder.EXIT_REFUSED
    assert "no users" in capsys.readouterr().err


# ── enqueue (guarded) ────────────────────────────────────────────────────


def _ids_file(tmp_path, ids: Iterable[str]) -> str:
    path = tmp_path / "reviewed.txt"
    path.write_text("\n".join(ids) + "\n")
    return str(path)


@pytest.mark.parametrize("confirm", [None, "staging", "production"])
def test_execute_without_the_matching_confirm_is_refused(tmp_path, confirm):
    world = _world()
    argv = BASE + ["--execute", "--ids-file", _ids_file(tmp_path, ["gone1"])]
    if confirm:
        argv += ["--confirm", confirm]

    assert _run(argv, world) == finder.EXIT_REFUSED
    assert world["sqs"].sent == []


def test_execute_requires_a_reviewed_ids_file():
    world = _world()

    assert _run(BASE + ["--execute", "--confirm", STAGE], world) == finder.EXIT_REFUSED
    assert world["sqs"].sent == []


def test_execute_enqueues_reviewed_ids_that_are_still_orphaned(tmp_path, capsys):
    world = _world()
    # live1 came back (or was listed by mistake), nobody is unknown.
    ids = _ids_file(tmp_path, ["gone1", "gone2", "live1", "nobody"])
    argv = BASE + ["--execute", "--confirm", STAGE, "--ids-file", ids]

    assert _run(argv, world) == finder.EXIT_OK

    sent = world["sqs"].sent
    assert [ErasureMessage.from_body(m["MessageBody"]).user_id for m in sent] == [
        "gone1",
        "gone2",
    ]
    assert {m["QueueUrl"] for m in sent} == {
        f"https://sqs/{SVC}-account-erasure-{STAGE}"
    }
    out = capsys.readouterr().out
    assert "skipped live1" in out and "skipped nobody" in out


def test_execute_refuses_when_most_owners_look_deleted(tmp_path, capsys):
    # Almost certainly the wrong pool: refuse instead of erasing everyone.
    world = _world(live=["someone-else"])
    ids = _ids_file(tmp_path, ["gone1", "live1"])
    argv = BASE + ["--execute", "--confirm", STAGE, "--ids-file", ids]

    assert _run(argv, world) == finder.EXIT_REFUSED
    assert world["sqs"].sent == []
    assert "wrong pool" in capsys.readouterr().err


def test_execute_reports_send_failures(tmp_path):
    world = _world()

    def boom(**kwargs: Any) -> Dict[str, str]:
        raise RuntimeError("sqs down")

    world["sqs"].send_message = boom
    ids = _ids_file(tmp_path, ["gone1"])
    argv = BASE + ["--execute", "--confirm", STAGE, "--ids-file", ids]

    assert _run(argv, world) == finder.EXIT_SEND_FAILED


def test_dry_run_with_an_ids_file_sends_nothing(tmp_path):
    world = _world()

    assert _run(BASE + ["--ids-file", _ids_file(tmp_path, ["gone1"])], world) == 0
    assert world["sqs"].sent == []


# ── half-deleted accounts (marker written, login still alive) ────────────


def _half_deleted_world() -> Dict[str, Any]:
    world = _world(live=("live1", "live2", "live3", "half1"))
    # half1: erasure requested (marker written), then the Cognito delete
    # failed, so the login is alive but Reflection Room returns 401.
    world["dynamodb"].tables[_name("pattern-observations")] = ReadOnlyTable(
        [
            {"user_id": "half1", "sk": "~erased"},
            {"user_id": "erased1", "sk": "~erased"},  # login gone: fully done
            {"user_id": "live1", "sk": "src#a#obs#x"},
        ]
    )
    return world


def test_accounts_with_a_marker_and_a_live_login_are_found():
    world = _half_deleted_world()
    found = finder.find_orphans(
        world["dynamodb"], world["cognito"], stage=STAGE, pool_id=POOL
    )

    assert found.marked_but_live == ["half1"]
    assert "half1" not in found.owners  # never an erasure target


def test_half_deleted_accounts_are_reported_and_never_enqueued(tmp_path, capsys):
    world = _half_deleted_world()
    ids = tmp_path / "ids.txt"
    ids.write_text("half1\n")

    code = _run(BASE + ["--ids-file", str(ids), "--execute", "--confirm", STAGE], world)

    out = capsys.readouterr().out
    assert "marked erased but login still live: 1" in out
    assert "half1" in out
    assert world["sqs"].sent == []
    assert code == finder.EXIT_OK


def test_marker_rows_and_live_login_is_reported_not_targeted():
    # The job also failed: marker, leftover rows AND a live login. Still a
    # human case, never an erasure target while the login exists.
    world = _half_deleted_world()
    world["dynamodb"].tables[_name("pattern-observations")] = ReadOnlyTable(
        [
            {"user_id": "half1", "sk": "~erased"},
            {"user_id": "half1", "sk": "src#a#obs#x"},
        ]
    )
    found = finder.find_orphans(
        world["dynamodb"], world["cognito"], stage=STAGE, pool_id=POOL
    )

    assert found.marked_but_live == ["half1"]
    assert "half1" not in found.owners
