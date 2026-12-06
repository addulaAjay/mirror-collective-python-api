"""Data-protection guards on the infrastructure template.

Point-in-time recovery was off on every production table until 2026-12-06,
and the vault bucket had no versioning, so neither a bad migration nor an
accidental delete could be undone. These tests keep it that way going
forward: a new table or bucket that forgets the setting fails CI instead of
shipping unprotected.
"""

from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

SERVERLESS_YML = Path(__file__).resolve().parent.parent / "serverless.yml"


class _CfnLoader(yaml.SafeLoader):
    """SafeLoader that accepts CloudFormation short-form tags (!Ref, !Sub...)."""


def _construct_any_tag(loader: yaml.SafeLoader, tag_suffix: str, node: Any) -> Any:
    if isinstance(node, yaml.ScalarNode):
        return loader.construct_scalar(node)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node)
    return loader.construct_mapping(node)


_CfnLoader.add_multi_constructor("!", _construct_any_tag)


@pytest.fixture(scope="module")
def resources() -> Dict[str, Any]:
    template = yaml.load(SERVERLESS_YML.read_text(), Loader=_CfnLoader)
    return template["resources"]["Resources"]


def _of_type(resources: Dict[str, Any], cfn_type: str) -> Dict[str, Any]:
    return {k: v for k, v in resources.items() if v.get("Type") == cfn_type}


def test_template_declares_dynamodb_tables(resources):
    # Guards the guard: a parsing change that found zero tables would make
    # the PITR test below pass vacuously.
    assert len(_of_type(resources, "AWS::DynamoDB::Table")) >= 22


def test_every_dynamodb_table_has_point_in_time_recovery(resources):
    missing = [
        name
        for name, res in _of_type(resources, "AWS::DynamoDB::Table").items()
        if not res["Properties"]
        .get("PointInTimeRecoverySpecification", {})
        .get("PointInTimeRecoveryEnabled")
    ]
    assert missing == [], f"Tables without PITR: {missing}"


def test_vault_media_bucket_is_versioned(resources):
    props = resources["EchoVaultMediaBucket"]["Properties"]
    assert props["VersioningConfiguration"]["Status"] == "Enabled"


def test_vault_media_bucket_expires_noncurrent_versions(resources):
    rules = resources["EchoVaultMediaBucket"]["Properties"]["LifecycleConfiguration"][
        "Rules"
    ]
    by_id = {r["Id"]: r for r in rules}
    # Without expiry, versioning keeps every overwritten object forever.
    assert (
        by_id["ExpireNoncurrentVersions"]["NoncurrentVersionExpiration"][
            "NoncurrentDays"
        ]
        == 30
    )
    # The pre-existing multipart cleanup rule must survive alongside it.
    assert "AbortIncompleteMultipartUpload" in by_id
