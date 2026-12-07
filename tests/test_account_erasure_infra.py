"""Infrastructure guards for the account-erasure queue (serverless.yml).

Merging to main deploys production, so the template is under test: the
queue delays jobs past any in-flight API request, retries a bounded number
of times into an alarmed DLQ, the failure log is alarmed, the API may send
to the queue, batch deletes are allowed, and nothing is added to the (full)
Lambda environment.
"""

from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

from src.app.services.account_erasure import ERASURE_FAILED_LOG
from tests.test_serverless_data_protection import _CfnLoader

SERVERLESS_YML = Path(__file__).resolve().parent.parent / "serverless.yml"
STAGE_VAR = "${self:provider.stage}"


@pytest.fixture(scope="module")
def template() -> Dict[str, Any]:
    return yaml.load(SERVERLESS_YML.read_text(), Loader=_CfnLoader)


@pytest.fixture(scope="module")
def resources(template) -> Dict[str, Any]:
    return template["resources"]["Resources"]


def test_queue_names_follow_the_registry(template):
    names = template["custom"]["names"]
    assert names["SQS_ACCOUNT_ERASURE_QUEUE"] == (
        "${self:service}-account-erasure-" + STAGE_VAR
    )
    assert names["SQS_ACCOUNT_ERASURE_DLQ"] == (
        "${self:service}-account-erasure-dlq-" + STAGE_VAR
    )


def test_queue_retries_into_a_kept_dlq(resources):
    queue = resources["AccountErasureQueue"]["Properties"]
    dlq = resources["AccountErasureDLQ"]["Properties"]
    assert queue["QueueName"] == "${self:custom.names.SQS_ACCOUNT_ERASURE_QUEUE}"
    assert dlq["QueueName"] == "${self:custom.names.SQS_ACCOUNT_ERASURE_DLQ}"
    policy = queue["RedrivePolicy"]
    assert policy["deadLetterTargetArn"] == {"Fn::GetAtt": ["AccountErasureDLQ", "Arn"]}
    assert 3 <= policy["maxReceiveCount"] <= 10
    assert dlq["MessageRetentionPeriod"] == 1209600
    assert queue["SqsManagedSseEnabled"] is True
    assert dlq["SqsManagedSseEnabled"] is True


def test_job_waits_for_in_flight_requests(template, resources):
    # A request that passed the erasure gate just before the marker was
    # written must have finished (API timeout) before the rows are deleted,
    # or it could write one back.
    api_timeout = template["provider"]["timeout"]
    assert resources["AccountErasureQueue"]["Properties"]["DelaySeconds"] >= (
        2 * api_timeout
    )


def test_visibility_timeout_covers_the_consumer(template, resources):
    fn = template["functions"]["accountErasure"]
    visibility = resources["AccountErasureQueue"]["Properties"]["VisibilityTimeout"]
    assert visibility >= 6 * fn["timeout"]


def test_consumer(template):
    fn = template["functions"]["accountErasure"]
    assert fn["handler"] == "src/app/jobs/account_erasure_job.lambda_handler"
    assert "environment" not in fn
    (event,) = fn["events"]
    sqs = event["sqs"]
    assert sqs["arn"] == {"Fn::GetAtt": ["AccountErasureQueue", "Arn"]}
    assert sqs["functionResponseType"] == "ReportBatchItemFailures"
    assert sqs["batchSize"] == 1


def test_dlq_depth_is_alarmed(resources):
    alarm = resources["AccountErasureDLQAlarm"]["Properties"]
    assert alarm["Namespace"] == "AWS/SQS"
    assert alarm["MetricName"] == "ApproximateNumberOfMessagesVisible"
    assert alarm["Dimensions"] == [
        {"Name": "QueueName", "Value": "${self:custom.names.SQS_ACCOUNT_ERASURE_DLQ}"}
    ]
    assert alarm["Threshold"] == 1
    assert alarm["AlarmActions"] == [{"Ref": "OpsAlertTopic"}]


@pytest.mark.parametrize(
    "name,log_group",
    [
        (
            "AccountErasureFailureMetricFilter",
            "/aws/lambda/${self:service}-${self:provider.stage}-api",
        ),
        (
            "AccountErasureJobFailureMetricFilter",
            "/aws/lambda/${self:service}-${self:provider.stage}-accountErasure",
        ),
    ],
)
def test_failure_log_feeds_one_metric(resources, name, log_group):
    resource = resources[name]
    props = resource["Properties"]
    assert props["LogGroupName"] == log_group
    assert props["FilterPattern"] == f'"{ERASURE_FAILED_LOG}"'
    (transform,) = props["MetricTransformations"]
    assert transform["MetricName"] == "ReflectionRoomErasureFailures"
    assert transform["MetricNamespace"] == "MirrorCollective"
    if "accountErasure" in log_group:
        # The function's log group is created by Serverless in the same stack.
        assert resource["DependsOn"] == "AccountErasureLogGroup"


def test_failure_metric_is_alarmed(resources):
    alarm = resources["AccountErasureFailureAlarm"]["Properties"]
    assert alarm["Namespace"] == "MirrorCollective"
    assert alarm["MetricName"] == "ReflectionRoomErasureFailures"
    assert alarm["Threshold"] == 1
    assert alarm["TreatMissingData"] == "notBreaching"
    assert alarm["AlarmActions"] == [{"Ref": "OpsAlertTopic"}]


def _statements(template):
    return template["provider"]["iam"]["role"]["statements"]


def test_api_may_send_to_the_queue(template):
    allowed = [
        s
        for s in _statements(template)
        if "sqs:SendMessage" in s["Action"]
        and {"Fn::GetAtt": ["AccountErasureQueue", "Arn"]} in s["Resource"]
    ]
    assert allowed


def test_batch_deletes_are_allowed_on_the_tables(template):
    # batch_writer (erase_user, delete_for_user) is BatchWriteItem; without
    # the grant every erasure fails with AccessDenied in AWS. It has its own
    # statement, granted once, on exactly the tables that batch-write
    # (tests/test_repository_iam_grants.py).
    (ddb,) = [
        s for s in _statements(template) if "dynamodb:BatchWriteItem" in s["Action"]
    ]
    assert ddb["Action"] == ["dynamodb:BatchWriteItem"]
    for table in (
        "PatternObservationsTable",
        "PatternSnapshotsTable",
        "PracticeRecordsTable",
        "PracticeCompletionsTable",
        "UserPersonalizationTable",
        "EchoLoopStateTable",
        "ReflectionSessionsTable",
    ):
        assert {"Fn::GetAtt": [table, "Arn"]} in ddb["Resource"], table
