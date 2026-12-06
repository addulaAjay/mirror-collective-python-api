"""The mock-user auth bypass must never activate inside a deployed Lambda.

ENVIRONMENT=development|test makes get_current_user hand `mock-user-123` to
any tokenless request. That is meant for local runs only. With staging and
production now sharing one AWS account and the same template, a single
mis-set variable on a deployed stage would open every authenticated route.
The Lambda runtime always sets AWS_LAMBDA_FUNCTION_NAME, so its presence is
a reliable "this is deployed" signal that config cannot accidentally unset.
"""

import pytest

from src.app.core.security import _is_dev_environment


@pytest.mark.parametrize("env", ["development", "test", "DEVELOPMENT"])
def test_dev_mode_is_honoured_locally(monkeypatch, env):
    monkeypatch.delenv("AWS_LAMBDA_FUNCTION_NAME", raising=False)
    monkeypatch.setenv("ENVIRONMENT", env)
    assert _is_dev_environment() is True


@pytest.mark.parametrize("env", ["development", "test"])
def test_dev_mode_is_refused_inside_a_lambda(monkeypatch, env):
    monkeypatch.setenv("AWS_LAMBDA_FUNCTION_NAME", "mirror-collective-staging-api")
    monkeypatch.setenv("ENVIRONMENT", env)
    assert _is_dev_environment() is False


def test_non_dev_environment_is_never_dev(monkeypatch):
    monkeypatch.delenv("AWS_LAMBDA_FUNCTION_NAME", raising=False)
    monkeypatch.setenv("ENVIRONMENT", "production")
    assert _is_dev_environment() is False
