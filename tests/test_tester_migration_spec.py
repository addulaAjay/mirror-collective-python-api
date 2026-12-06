"""Every table the stack defines must be explicitly handled by the migration.

A new user-keyed table that nobody adds here would silently not migrate.
This forces the decision: copy it, copy it as a child of another table,
or skip it with a reason.
"""

from pathlib import Path

import pytest
import yaml

from scripts.tester_migration.spec import (
    CHILD_TABLES,
    COPY_TABLES,
    SKIPPED_TABLES,
    SafeTarget,
    stage_name,
)

SERVERLESS_YML = Path(__file__).resolve().parent.parent / "serverless.yml"


class _Loader(yaml.SafeLoader):
    pass


_Loader.add_multi_constructor("!", lambda loader, suffix, node: None)


def _declared_tables() -> set:
    names = yaml.load(SERVERLESS_YML.read_text(), Loader=_Loader)["custom"]["names"]
    return {k for k in names if k.startswith("DYNAMODB_")}


def test_every_declared_table_is_handled():
    handled = {t.key for t in COPY_TABLES} | set(CHILD_TABLES) | set(SKIPPED_TABLES)
    assert _declared_tables() - handled == set(), "decide copy/child/skip"
    assert handled - _declared_tables() == set(), "spec names a table that is gone"


def test_no_table_is_both_copied_and_skipped():
    copied = {t.key for t in COPY_TABLES}
    assert copied.isdisjoint(SKIPPED_TABLES)
    assert copied.isdisjoint(CHILD_TABLES)


def test_every_skip_has_a_reason():
    assert all(reason.strip() for reason in SKIPPED_TABLES.values())


def test_stage_name_matches_the_live_pattern():
    assert stage_name("DYNAMODB_USERS_TABLE", "production-v2") == (
        "mirror-collective-python-api-users-production-v2"
    )
    assert stage_name("ECHO_MEDIA_BUCKET", "staging") == (
        "mirror-collective-vault-storage-staging"
    )


@pytest.mark.parametrize(
    "name",
    [
        "mirror-collective-python-api-users-production-v2",
        "mirror-collective-vault-storage-production-v2",
        "something-else",
    ],
)
def test_safe_target_refuses_anything_not_staging(name):
    with pytest.raises(PermissionError):
        SafeTarget("staging").check(name)


def test_safe_target_allows_staging_names():
    guard = SafeTarget("staging")
    guard.check("mirror-collective-python-api-users-staging")
    guard.check("mirror-collective-vault-storage-staging")


def test_safe_target_refuses_a_production_target_stage():
    with pytest.raises(PermissionError):
        SafeTarget("production-v2")


def test_cli_rejects_malformed_tester_lines(tmp_path):
    from scripts.tester_migration.__main__ import _read_testers

    good = tmp_path / "ok.csv"
    good.write_text("# comment\na@x.com, 1111\n\nb@x.com,2222\n")
    assert [t.email for t in _read_testers(good)] == ["a@x.com", "b@x.com"]

    bad = tmp_path / "bad.csv"
    bad.write_text("a@x.com\n")
    with pytest.raises(SystemExit):
        _read_testers(bad)
