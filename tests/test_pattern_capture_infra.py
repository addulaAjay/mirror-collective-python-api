"""Infrastructure guards for the rr-1.1 capture queue (serverless.yml).

Merging to main deploys production, so the template itself is under test:
capture ships OFF, the queue has a DLQ that is alarmed, the consumer reports
partial batch failures, and nothing is added to the (full) Lambda
environment.
"""

from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

from src.app.services.patterns.capture.mode import PARAMETER_TEMPLATE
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
    assert names["SQS_PATTERN_CAPTURE_QUEUE"] == (
        "${self:service}-pattern-capture-" + STAGE_VAR
    )
    assert names["SQS_PATTERN_CAPTURE_DLQ"] == (
        "${self:service}-pattern-capture-dlq-" + STAGE_VAR
    )


def test_queue_dead_letters_after_bounded_retries(resources):
    queue = resources["PatternCaptureQueue"]["Properties"]
    dlq = resources["PatternCaptureDLQ"]["Properties"]
    assert queue["QueueName"] == "${self:custom.names.SQS_PATTERN_CAPTURE_QUEUE}"
    assert dlq["QueueName"] == "${self:custom.names.SQS_PATTERN_CAPTURE_DLQ}"
    policy = queue["RedrivePolicy"]
    assert policy["deadLetterTargetArn"] == {"Fn::GetAtt": ["PatternCaptureDLQ", "Arn"]}
    assert 2 <= policy["maxReceiveCount"] <= 5
    # DLQ keeps failures long enough to inspect and redrive.
    assert dlq["MessageRetentionPeriod"] == 1209600
    assert queue["SqsManagedSseEnabled"] is True
    assert dlq["SqsManagedSseEnabled"] is True


def test_visibility_timeout_covers_the_consumer(template, resources):
    fn = template["functions"]["patternCapture"]
    visibility = resources["PatternCaptureQueue"]["Properties"]["VisibilityTimeout"]
    # AWS guidance: at least 6x the function timeout for SQS event sources.
    assert visibility >= 6 * fn["timeout"]


def test_consumer_reports_partial_batch_failures(template):
    fn = template["functions"]["patternCapture"]
    assert fn["handler"] == "src/app/jobs/pattern_capture_job.lambda_handler"
    assert "environment" not in fn
    (event,) = fn["events"]
    sqs = event["sqs"]
    assert sqs["arn"] == {"Fn::GetAtt": ["PatternCaptureQueue", "Arn"]}
    assert sqs["functionResponseType"] == "ReportBatchItemFailures"
    assert sqs["batchSize"] <= 5
    # Caps parallel extractions (OpenAI rate limits, cost).
    assert sqs["maximumConcurrency"] == 2


def test_dlq_depth_is_alarmed(resources):
    alarm = resources["PatternCaptureDLQAlarm"]["Properties"]
    assert alarm["Namespace"] == "AWS/SQS"
    assert alarm["MetricName"] == "ApproximateNumberOfMessagesVisible"
    assert alarm["Dimensions"] == [
        {
            "Name": "QueueName",
            "Value": "${self:custom.names.SQS_PATTERN_CAPTURE_DLQ}",
        }
    ]
    assert alarm["Threshold"] == 1
    assert alarm["AlarmActions"] == [{"Ref": "OpsAlertTopic"}]


def test_capture_mode_per_stage(template, resources):
    # Capture shipped off everywhere. Owner decision 2026-12-08: production-v2
    # captures for all users. Staging stays off. Turning it off again is this
    # value plus a deploy (CAPTURE_PIPELINE.md "durable kill switch").
    modes = template["custom"]["patternCapture"]["mode"]
    assert modes == {"staging": "off", "production-v2": "all"}, modes
    assert template["custom"]["patternCapture"]["modeForStage"] == (
        "${self:custom.patternCapture.mode.${self:provider.stage}, 'off'}"
    )
    param = resources["PatternCaptureModeParameter"]["Properties"]
    assert param["Name"] == PARAMETER_TEMPLATE.format(stage=STAGE_VAR)
    assert param["Value"] == "${self:custom.patternCapture.modeForStage}"
    assert param["AllowedPattern"] == "^(off|testers|all)$"


def test_no_capture_setting_in_the_lambda_environment(template):
    env = template["provider"]["environment"]
    assert not [k for k in env if "CAPTURE" in k or "SQS" in k]


def _statements(template):
    return template["provider"]["iam"]["role"]["statements"]


def test_api_may_send_to_the_queue_and_read_the_mode(template):
    by_action: Dict[str, list] = {}
    for st in _statements(template):
        for action in st["Action"]:
            by_action.setdefault(action, []).extend(st["Resource"])
    queue_arn = {"Fn::GetAtt": ["PatternCaptureQueue", "Arn"]}
    assert queue_arn in by_action["sqs:SendMessage"]
    assert queue_arn in by_action["sqs:GetQueueUrl"]
    ssm_resources = by_action["ssm:GetParameter"]
    assert len(ssm_resources) == 1
    assert "reflection-room/capture-mode" in str(ssm_resources[0])


def test_pending_timeout_outlasts_sqs_redelivery(template, resources):
    # A source is reported 'error' (and Retry re-enqueues it) once it has been
    # pending this long. SQS may still hold and redeliver the original record
    # for VisibilityTimeout x maxReceiveCount after its first receive, plus any
    # backlog before that (alarmed at the backlog threshold). A shorter timeout
    # lets Retry enqueue a duplicate of work SQS still owns.
    from src.app.services.patterns.config import load_scoring_config

    queue = resources["PatternCaptureQueue"]["Properties"]
    redelivery_s = (
        queue["VisibilityTimeout"] * queue["RedrivePolicy"]["maxReceiveCount"]
    )
    backlog_s = resources["PatternCaptureBacklogAlarm"]["Properties"]["Threshold"]
    timeout_min = load_scoring_config().analysis_pending_timeout_minutes
    assert timeout_min > redelivery_s / 60
    assert timeout_min * 60 >= redelivery_s + backlog_s
