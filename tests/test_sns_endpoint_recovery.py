"""Recovering a platform endpoint that SNS says already exists.

``CreatePlatformEndpoint`` is only idempotent while the stored attributes
match. Once iOS disables an endpoint after repeated delivery failures — or the
device token rotates — SNS rejects re-registration with::

    InvalidParameter: Token Reason: Endpoint arn:...:endpoint/APNS/app/<id>
    already exists with the same Token, but different attributes.

The ARN is in the message, so the endpoint is recoverable; the previous code
logged the error and re-raised, which permanently stranded the device. Seen in
production for two users (26 failures in 7 days to 2026-11-25), who received no
push notifications at all as a result.

AWS's documented recovery: pull the ARN out of the message, re-enable it and
refresh the token.
"""

import os
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError

EXISTING_ARN = (
    "arn:aws:sns:us-east-1:542298339159:endpoint/APNS/"
    "mirror-collective-ios-production-v2/c445fd94-1566-3ccb-9c56-1b43b905c52e"
)


def _already_exists_error() -> ClientError:
    return ClientError(
        {
            "Error": {
                "Code": "InvalidParameter",
                "Message": (
                    f"Invalid parameter: Token Reason: Endpoint {EXISTING_ARN} "
                    "already exists with the same Token, but different attributes."
                ),
            }
        },
        "CreatePlatformEndpoint",
    )


@pytest.fixture
def sns():
    os.environ.setdefault("SNS_TOPIC_ARN", "arn:aws:sns:us-east-1:123:test")
    os.environ.setdefault("AWS_SNS_REGION", "us-east-1")
    os.environ.setdefault("SNS_ANDROID_APP_ARN", "arn:aws:sns:us-east-1:123:android")
    os.environ.setdefault("SNS_IOS_APP_ARN", "arn:aws:sns:us-east-1:123:ios")

    mock_client = MagicMock()
    with patch("boto3.client", return_value=mock_client):
        from src.app.services.sns_service import SNSService

        service = SNSService()
        service._sns = mock_client
        yield service, mock_client


class TestEndpointAlreadyExists:
    def test_returns_the_existing_endpoint_instead_of_raising(self, sns):
        service, client = sns
        client.create_platform_endpoint.side_effect = _already_exists_error()
        client.get_endpoint_attributes.return_value = {
            "Attributes": {"Enabled": "false", "Token": "old-token"}
        }

        arn = service.create_platform_endpoint("new-token", "ios", "user-1")

        assert arn == EXISTING_ARN

    def test_re_enables_a_disabled_endpoint_and_refreshes_the_token(self, sns):
        # The whole point: iOS disabled it, so simply returning the ARN would
        # hand back a dead endpoint that silently drops every push.
        service, client = sns
        client.create_platform_endpoint.side_effect = _already_exists_error()
        client.get_endpoint_attributes.return_value = {
            "Attributes": {"Enabled": "false", "Token": "old-token"}
        }

        service.create_platform_endpoint("new-token", "ios", "user-1")

        client.set_endpoint_attributes.assert_called_once()
        kwargs = client.set_endpoint_attributes.call_args.kwargs
        assert kwargs["EndpointArn"] == EXISTING_ARN
        assert kwargs["Attributes"]["Enabled"] == "true"
        assert kwargs["Attributes"]["Token"] == "new-token"
        assert kwargs["Attributes"]["CustomUserData"] == "user-1"

    def test_leaves_a_healthy_endpoint_untouched(self, sns):
        # Already enabled with the same token — no write, so we don't churn
        # SNS on every app launch.
        service, client = sns
        client.create_platform_endpoint.side_effect = _already_exists_error()
        client.get_endpoint_attributes.return_value = {
            "Attributes": {"Enabled": "true", "Token": "new-token"}
        }

        arn = service.create_platform_endpoint("new-token", "ios", "user-1")

        assert arn == EXISTING_ARN
        client.set_endpoint_attributes.assert_not_called()

    def test_recovers_even_when_the_attribute_read_fails(self, sns):
        # GetEndpointAttributes can itself fail; the ARN is still valid and
        # usable, so a read failure must not strand the device again.
        service, client = sns
        client.create_platform_endpoint.side_effect = _already_exists_error()
        client.get_endpoint_attributes.side_effect = Exception("boom")

        arn = service.create_platform_endpoint("new-token", "ios", "user-1")

        assert arn == EXISTING_ARN


class TestUnrelatedFailuresStillRaise:
    def test_a_different_invalid_parameter_still_raises(self, sns):
        # Only the "already exists" shape is recoverable. Anything else is a
        # real misconfiguration and must stay loud.
        service, client = sns
        client.create_platform_endpoint.side_effect = ClientError(
            {
                "Error": {
                    "Code": "InvalidParameter",
                    "Message": "Invalid parameter: Token",
                }
            },
            "CreatePlatformEndpoint",
        )

        with pytest.raises(Exception):
            service.create_platform_endpoint("t", "ios", "user-1")

    def test_an_authorization_error_still_raises(self, sns):
        service, client = sns
        client.create_platform_endpoint.side_effect = ClientError(
            {"Error": {"Code": "AuthorizationError", "Message": "nope"}},
            "CreatePlatformEndpoint",
        )

        with pytest.raises(Exception):
            service.create_platform_endpoint("t", "ios", "user-1")

    def test_the_happy_path_is_unchanged(self, sns):
        service, client = sns
        client.create_platform_endpoint.return_value = {"EndpointArn": "arn:new"}

        assert service.create_platform_endpoint("t", "ios", "user-1") == "arn:new"
        client.get_endpoint_attributes.assert_not_called()
