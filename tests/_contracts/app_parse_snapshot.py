"""Line-for-line Python port of the app's strict rr-1.1 snapshot parser.

Source of truth: mirror_collective_app/MirrorCollectiveApp/src/features/
reflection-room/v11/parseSnapshot.ts. The app rejects any payload this
rejects (handoff §14: "Reject the invalid payload and log a contract fault"),
so backend tests run real GET /echo/snapshot bodies through it. If the app's
parser changes, update this port in the same change.

Note: the app reads the snapshot at the top level of the response body (no
``{success, data}`` envelope).
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, NoReturn, Optional

LOOP_FAMILIES = (
    "pressure",
    "overwhelm",
    "grief",
    "self_silencing",
    "agency",
    "transition",
)
TREND_STATES = ("rising", "steady", "softening")
SNAPSHOT_STATUSES = ("ready", "insufficient_evidence", "stale")
ANALYSIS_STATUSES = ("complete", "pending", "error")
TREND_STATUSES = ("available", "insufficient_history")
INTENSITY_LABELS = ("low", "medium", "high")
MAX_LOOPS = len(LOOP_FAMILIES)


class SnapshotContractError(ValueError):
    pass


def _fail(message: str) -> NoReturn:
    raise SnapshotContractError(f"rr-1.1 snapshot contract: {message}")


def _obj(value: Any, where: str) -> Dict[str, Any]:
    if not isinstance(value, dict):
        _fail(f"{where} must be an object")
    return value


def _str(o: Dict[str, Any], key: str, where: str) -> str:
    v = o.get(key)
    if not isinstance(v, str) or len(v) == 0:
        _fail(f"{where}.{key} must be a string")
    return v


def _str_or_null(o: Dict[str, Any], key: str, where: str) -> Optional[str]:
    # TS: o[key] === null ? null : str(...) — a missing key is NOT null.
    if key in o and o[key] is None:
        return None
    return _str(o, key, where)


def _one_of(o: Dict[str, Any], key: str, allowed, where: str) -> str:
    v = o.get(key)
    if not isinstance(v, str) or v not in allowed:
        _fail(f"{where}.{key} must be one of {'|'.join(allowed)}")
    return v


def _is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _parse_loop(raw: Any, i: int) -> Dict[str, Any]:
    where = f"loops[{i}]"
    o = _obj(raw, where)
    trend_status = _one_of(o, "trend_status", TREND_STATUSES, where)
    # TS: o.trend_state === null — a missing key is undefined, not null.
    trend_state = (
        None
        if ("trend_state" in o and o["trend_state"] is None)
        else _one_of(o, "trend_state", TREND_STATES, where)
    )
    if (trend_state is None) != (trend_status == "insufficient_history"):
        _fail(
            f"{where}: trend_state is null exactly when trend_status is "
            "insufficient_history"
        )
    score: Any = o.get("intensity_score")
    # TS: Number.isFinite(score) && 0 <= score <= 1 (NaN/inf rejected).
    if not _is_number(score) or not math.isfinite(score) or not 0 <= score <= 1:
        _fail(f"{where}.intensity_score must be a number in [0, 1]")
    if not isinstance(o.get("recently_changed"), bool):
        _fail(f"{where}.recently_changed must be boolean")
    tags = o.get("pattern_tags")
    if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
        _fail(f"{where}.pattern_tags must be a string array")
    return {
        "loop_family": _one_of(o, "loop_family", LOOP_FAMILIES, where),
        "trend_state": trend_state,
        "trend_status": trend_status,
        "intensity_score": score,
        "intensity_label": _one_of(o, "intensity_label", INTENSITY_LABELS, where),
        "last_seen": _str(o, "last_seen", where),
        "recently_changed": o["recently_changed"],
        "icon_key": _str(o, "icon_key", where),
        "reflection_line": _str(o, "reflection_line", where),
        "action_label": _str(o, "action_label", where),
        "pattern_tags": list(tags),
    }


def _parse_motif(raw: Any) -> Optional[Dict[str, str]]:
    if raw is None:
        return None
    o = _obj(raw, "motif_session")
    return {
        "id": _str(o, "id", "motif_session"),
        "motif_id": _str(o, "motif_id", "motif_session"),
        "expires_at": _str(o, "expires_at", "motif_session"),
    }


def parse_snapshot(raw: Any) -> Dict[str, Any]:
    o = _obj(raw, "snapshot")
    if not isinstance(o.get("loops"), list):
        _fail("loops must be an array")
    if len(o["loops"]) > MAX_LOOPS:
        _fail(f"at most {MAX_LOOPS} loops")
    loops: List[Dict[str, Any]] = [_parse_loop(r, i) for i, r in enumerate(o["loops"])]
    status = _one_of(o, "status", SNAPSHOT_STATUSES, "snapshot")
    if status != "ready" and loops:
        _fail(f"status {status} must have no loops")
    if len({loop["loop_family"] for loop in loops}) != len(loops):
        _fail("one loop per family")
    return {
        "snapshot_id": _str(o, "snapshot_id", "snapshot"),
        "config_version": _str(o, "config_version", "snapshot"),
        "generated_at": _str(o, "generated_at", "snapshot"),
        "observed_through": _str_or_null(o, "observed_through", "snapshot"),
        "status": status,
        "analysis_status": _one_of(o, "analysis_status", ANALYSIS_STATUSES, "snapshot"),
        # TS: o.motif_session ?? null — missing and null both mean none.
        "motif_session": _parse_motif(o.get("motif_session")),
        "loops": loops,
    }
