"""Every Cognito admin/pool call the code makes must be granted in IAM.

Found 2026-12-06: admin_user_global_sign_out (called on every logout),
admin_disable_user and admin_update_user_attributes had never been granted.
Logout swallowed the AccessDenied with a warning, so tokens were not
revoked. Admin and describe-pool calls are the IAM-authorised ones; the
client-id/access-token calls (sign_up, initiate_auth, get_user, ...) are not.
"""

import re
from pathlib import Path

import yaml

from tests.test_serverless_data_protection import _CfnLoader

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
SERVERLESS_YML = ROOT / "serverless.yml"

# Matches calls and bare method references (`self.client.admin_get_user,` is
# passed to an executor), anywhere in src/.
_CALL = re.compile(
    r"\.((?:admin_[a-z_]+)|(?:describe_user_pool(?:_client)?)|(?:list_users))\b"
)


def _to_action(method: str) -> str:
    """boto3 snake_case method -> IAM action, e.g. admin_get_user -> AdminGetUser."""
    return "cognito-idp:" + "".join(part.capitalize() for part in method.split("_"))


def _code_actions() -> set:
    actions = set()
    for path in SRC.rglob("*.py"):
        for line in path.read_text().splitlines():
            if line.lstrip().startswith(("#", "def ", "async def ")):
                continue
            actions |= {_to_action(m) for m in _CALL.findall(line)}
    return actions


def _granted_actions() -> set:
    """Cognito actions in Allow statements of the parsed IAM role (a comment
    or a string elsewhere in serverless.yml does not count)."""
    template = yaml.load(SERVERLESS_YML.read_text(), Loader=_CfnLoader)
    granted: set = set()
    for st in template["provider"]["iam"]["role"]["statements"]:
        if st.get("Effect") != "Allow":
            continue
        actions = st.get("Action") or []
        granted |= {a for a in actions if str(a).startswith("cognito-idp:")}
    return granted


def test_the_scan_finds_the_known_admin_calls():
    # Guards the guard: if the regex stopped matching, the coverage test
    # below would pass vacuously.
    assert {
        "cognito-idp:AdminGetUser",
        "cognito-idp:AdminDeleteUser",
        "cognito-idp:ListUsers",
    } <= _code_actions()


def test_every_cognito_admin_call_is_granted():
    missing = sorted(_code_actions() - _granted_actions())
    assert missing == [], f"Called in code but not granted in serverless.yml: {missing}"
