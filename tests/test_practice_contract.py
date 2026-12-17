"""rr-1.1 practice wire contract: backend ↔ app round trip (handoff §13, §14).

1. Requests shaped exactly like the app's TypeScript request types are
   accepted; responses have exactly the app's response fields and types.
2. Typed failures use the app's error envelope ``{error, message,
   next_eligible_at}`` and decode, through a port of client.ts
   ``fromEnvelope``, to the codes the screens branch on.
3. When the app checkout is available (sibling ``mirror_collective_app`` or
   ``RR_APP_DIR``), the committed mirror in tests/_contracts/app_practice_types
   is compared with the app's types.ts, client.ts and config.ts.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import typing
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Optional
from urllib.parse import quote

import pytest

from scripts.generate_rr_fixtures import FIXTURES_DIR
from src.app.api.practice_routes import (
    CompletePracticeRequest,
    RecommendPracticeRequest,
    SourceScreen,
)
from src.app.services.patterns.config import FAMILIES
from tests._contracts.app_practice_types import (
    ENDPOINTS,
    ERROR_ENVELOPE_FIELDS,
    INTERFACES,
    KNOWN_CODES,
    SOURCE_SCREENS,
)
from tests.test_practice_routes import (  # noqa: F401  (pytest fixtures)
    _complete,
    _feedback,
    _recommend,
    _seed,
    client,
    env,
)

TREND_STATES = ("rising", "steady", "softening")
_LEGACY_FEEDBACK_PATH = "/api/practice/completions/{completion_id}/feedback"
_APP_SUBDIR = Path("mirror_collective_app") / "MirrorCollectiveApp"
_V11 = Path("src") / "features" / "reflection-room" / "v11"


# ── mirror → value validators ────────────────────────────────────────────────


def _is_str(v: Any) -> bool:
    return isinstance(v, str)


_CHECKS: Dict[str, Callable[[Any], bool]] = {
    "string": _is_str,
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "string[]": lambda v: isinstance(v, list) and all(_is_str(s) for s in v),
    "boolean | null": lambda v: v is None or isinstance(v, bool),
    "TrendState | null": lambda v: v is None or v in TREND_STATES,
    "LoopFamily": lambda v: v in FAMILIES,
    "SourceScreen": lambda v: v in SOURCE_SCREENS,
}


def _assert_shape(interface: str, value: Any) -> None:
    fields = INTERFACES[interface]
    assert isinstance(value, dict), f"{interface}: not an object"
    assert set(value) == set(fields), f"{interface}: keys {sorted(value)}"
    for name, ts_type in fields.items():
        if ts_type in INTERFACES:
            _assert_shape(ts_type, value[name])
        else:
            assert _CHECKS[ts_type](value[name]), f"{interface}.{name}={value[name]!r}"


class _AppError(Exception):
    def __init__(self, code: str, message: str, next_eligible_at: Optional[str]):
        super().__init__(message)
        self.code = code
        self.next_eligible_at = next_eligible_at


def _app_unwrap(body: Any) -> Any:
    """Port of client.ts ``unwrap`` + ``fromEnvelope``."""
    if body is None:
        raise _AppError("unknown", "Empty response", None)
    err = body.get("error") if isinstance(body, dict) else None
    if isinstance(err, str) and err:
        code = err if err in KNOWN_CODES else "unknown"
        message = body.get("message") if isinstance(body.get("message"), str) else err
        nxt = body.get("next_eligible_at")
        return _AppError(code, message, nxt if isinstance(nxt, str) else None)
    return body


# ── 1. requests and responses ────────────────────────────────────────────────


def test_backend_accepts_every_app_source_screen():
    backend = set(typing.get_args(SourceScreen))
    assert set(SOURCE_SCREENS) <= backend


def test_request_models_have_exactly_the_app_fields():
    assert set(RecommendPracticeRequest.model_fields) == set(
        INTERFACES["RecommendPracticeRequestV11"]
    )
    assert set(CompletePracticeRequest.model_fields) == set(
        INTERFACES["CompletePracticeRequestV11"]
    )


def test_recommend_complete_feedback_round_trip(client, env):
    snap = _seed(env, "section6_rising_high")
    request = {
        "snapshot_id": snap.snapshot_id,
        "loop_family": "overwhelm",
        "trend_state": "rising",
        "source_screen": "mirror_moment",
    }
    _assert_shape("RecommendPracticeRequestV11", request)
    rec = client.post(
        ENDPOINTS["RECOMMEND_PRACTICE"],
        json=request,
        headers={"Idempotency-Key": "app-uuid-1"},
    )
    assert rec.status_code == 200, rec.text
    rec_body = _app_unwrap(rec.json())
    _assert_shape("RecommendPracticeResponseV11", rec_body)

    complete = {
        "completion_event_id": "app-uuid-2",
        "recommendation_id": rec_body["recommendation_id"],
        "snapshot_id": rec_body["snapshot_id"],
        "practice_id": rec_body["practice"]["id"],
        "source_screen": "mirror_moment",
        "helpful": None,
    }
    _assert_shape("CompletePracticeRequestV11", complete)
    # client.ts: Idempotency-Key = completion_event_id.
    done = client.post(
        ENDPOINTS["PRACTICE_COMPLETE"],
        json=complete,
        headers={"Idempotency-Key": complete["completion_event_id"]},
    )
    assert done.status_code == 200, done.text
    done_body = _app_unwrap(done.json())
    _assert_shape("CompletePracticeResponseV11", done_body)
    datetime.fromisoformat(done_body["completed_at"].replace("Z", "+00:00"))

    # The app no longer sends feedback (Figma drops the helpful row), but the
    # route stays for older builds: encoded id in the path, body {helpful}.
    path = _LEGACY_FEEDBACK_PATH.replace(
        "{completion_id}", quote(done_body["completion_id"], safe="")
    )
    for vote in (True, False, None):
        fb = client.patch(path, json={"helpful": vote})
        assert fb.status_code == 200, fb.text
        assert not isinstance(_app_unwrap(fb.json()), _AppError)


# ── 2. typed failures ────────────────────────────────────────────────────────


def _assert_envelope(body: Dict[str, Any]) -> None:
    assert set(body) <= set(ERROR_ENVELOPE_FIELDS)
    assert {"error", "message"} <= set(body)


def test_stale_snapshot_decodes(client, env):
    snap = _seed(env, "section6_rising_high")
    r = client.post(
        ENDPOINTS["RECOMMEND_PRACTICE"],
        json={
            "snapshot_id": snap.snapshot_id + "x",
            "loop_family": "overwhelm",
            "trend_state": "rising",
            "source_screen": "mirror_moment",
        },
        headers={"Idempotency-Key": "k"},
    )
    _assert_envelope(r.json())
    err = _app_unwrap(r.json())
    assert isinstance(err, _AppError)
    assert (err.code, err.next_eligible_at) == ("stale_snapshot", None)


def test_repeat_after_completion_is_a_recommendation_not_cooldown(client, env):
    # The family cooldown was removed: a repeat right after DONE is a 200.
    snap = _seed(env, "section6_rising_high")
    rec = _recommend(client, snap, "overwhelm", key="k1").json()
    _complete(client, rec)
    r = _recommend(client, snap, "overwhelm", key="k2")
    assert r.status_code == 200, r.text
    _assert_shape("RecommendPracticeResponseV11", r.json())


def test_legacy_cooldown_active_still_decodes_with_next_eligible_at():
    # Never served now, but older app builds still branch on the code; the
    # frozen fixture keeps the wire shape they understand.
    body = json.loads(
        (FIXTURES_DIR / "practice" / "error_cooldown_active.json").read_text()
    )["body"]
    _assert_envelope(body)
    err = _app_unwrap(body)
    assert isinstance(err, _AppError)
    assert err.code == "cooldown_active"
    assert err.next_eligible_at is not None
    datetime.fromisoformat(err.next_eligible_at.replace("Z", "+00:00"))


def test_no_eligible_practice_decodes(client, env):
    prefs = asyncio.run(env["prefs"].get_or_default("test-user-123"))
    prefs.flags.no_breathwork = True
    prefs.disallow_types = ["cognitive"]
    asyncio.run(env["prefs"].upsert(prefs))
    snap = _seed(env, "agency_low")
    r = _recommend(client, snap, "agency")
    _assert_envelope(r.json())
    err = _app_unwrap(r.json())
    assert isinstance(err, _AppError)
    assert (err.code, err.next_eligible_at) == ("no_eligible_practice", None)


def test_missing_completion_decodes_to_its_code(client, env):
    r = _feedback(client, "cmp_missing", True)
    _assert_envelope(r.json())
    err = _app_unwrap(r.json())
    assert isinstance(err, _AppError) and err.code == "completion_not_found"


def test_unrecognised_codes_decode_to_unknown():
    body = {"error": "some_future_code", "message": "x", "next_eligible_at": None}
    err = _app_unwrap(body)
    assert isinstance(err, _AppError) and err.code == "unknown"


# ── 3. mirror ↔ app source ───────────────────────────────────────────────────


def _app_dir() -> Optional[Path]:
    override = os.getenv("RR_APP_DIR")
    if override:
        return Path(override)
    for parent in Path(__file__).resolve().parents:
        candidate = parent / _APP_SUBDIR
        if (candidate / _V11 / "types.ts").is_file():
            return candidate
    return None


def _ts_interfaces(text: str) -> Dict[str, Dict[str, str]]:
    out: Dict[str, Dict[str, str]] = {}
    for m in re.finditer(r"export interface (\w+) \{(.*?)\n\}", text, re.S):
        fields: Dict[str, str] = {}
        for line in m.group(2).splitlines():
            line = line.strip()
            if not line or line.startswith(("/", "*")):
                continue
            fm = re.match(r"(\w+)\??:\s*(.+?);$", line)
            if fm:
                fields[fm.group(1)] = fm.group(2)
        out[m.group(1)] = fields
    return out


@pytest.fixture(scope="module")
def app_dir() -> Path:
    found = _app_dir()
    if found is None:
        pytest.skip("app checkout not found (set RR_APP_DIR to enable)")
    assert found is not None
    return found


def test_mirror_matches_app_types(app_dir: Path):
    parsed = _ts_interfaces((app_dir / _V11 / "types.ts").read_text())
    for name, fields in INTERFACES.items():
        assert parsed.get(name) == fields, f"{name} drifted from the app"


def test_mirror_matches_app_source_screen(app_dir: Path):
    text = (app_dir / _V11 / "types.ts").read_text()
    m = re.search(r"export type SourceScreen = ([^;]+);", text)
    assert m is not None
    assert tuple(re.findall(r"'(\w+)'", m.group(1))) == SOURCE_SCREENS


def test_mirror_matches_app_client(app_dir: Path):
    text = (app_dir / _V11 / "client.ts").read_text()
    m = re.search(r"const KNOWN_CODES[^=]*=\s*\[(.*?)\];", text, re.S)
    assert m is not None
    assert tuple(re.findall(r"'(\w+)'", m.group(1))) == KNOWN_CODES
    assert "'Idempotency-Key': req.completion_event_id" in text
    for name in ERROR_ENVELOPE_FIELDS:
        assert f"{name}?: unknown;" in text


def test_mirror_matches_app_endpoints(app_dir: Path):
    text = (app_dir / "src" / "constants" / "config" / "config.ts").read_text()
    for key, path in ENDPOINTS.items():
        assert f"{key}: '{path}'" in text, key
