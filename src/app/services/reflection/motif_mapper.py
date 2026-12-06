"""Tag → MotifPayload mapping (spec §5.1, §6.1).

Wraps :func:`load_motif_mapping` and produces the API response payload that
``POST /reflection/quiz`` returns.
"""

from __future__ import annotations

from typing import Dict, List, Optional

from pydantic import BaseModel

from ...core.exceptions import MotifNotFound
from .motif_mapping_loader import MotifEntry, load_motif_mapping


class MotifPayload(BaseModel):
    """Spec §5.1. Returned by ``POST /reflection/quiz``."""

    motif_id: str
    motif_name: str
    icon: str
    element: str
    tone_tag: str
    why_text: str
    room_skin: str
    scores: Dict[str, int]
    explanation: List[str]
    override_allowed: bool


def build_motif_payload(
    tag: str,
    scores: Dict[str, int],
    explanation: List[str],
    override_allowed: bool,
) -> MotifPayload:
    """Look up the motif row for ``tag`` and assemble a ``MotifPayload``."""
    entry: MotifEntry = load_motif_mapping().lookup(tag)
    return MotifPayload(
        motif_id=entry.motif_id,
        motif_name=entry.motif_name,
        icon=entry.icon,
        element=entry.element,
        tone_tag=entry.tone_tag,
        why_text=entry.why_text,
        room_skin=entry.room_skin,
        scores=scores,
        explanation=explanation,
        override_allowed=override_allowed,
    )


def build_payload_from_session(
    motif_id: str,
    scores: Dict[str, int],
    explanation: List[str],
    override_allowed: bool,
) -> MotifPayload:
    """Same as ``build_motif_payload`` but keyed by ``motif_id`` (used by the
    PUT /me/reflection/room override path)."""
    entry = load_motif_mapping().lookup_by_motif_id(motif_id)
    return MotifPayload(
        motif_id=entry.motif_id,
        motif_name=entry.motif_name,
        icon=entry.icon,
        element=entry.element,
        tone_tag=entry.tone_tag,
        why_text=entry.why_text,
        room_skin=entry.room_skin,
        scores=scores,
        explanation=explanation,
        override_allowed=override_allowed,
    )


# ------------------------------------------------------------------
# Handoff V1.1 motif ids
# ------------------------------------------------------------------
# The mapping file and stored sessions keep the V1 ids so app builds that read
# the V1 ``motif`` block are unaffected. The rr-1.1 ``motif_session`` speaks the
# handoff ids. Only three differ.
_V1_TO_HANDOFF: Dict[str, str] = {
    "radiant_burst": "burst",
    "water_drop": "tear",
    "brick_stack": "brick",
}
_HANDOFF_TO_V1: Dict[str, str] = {v: k for k, v in _V1_TO_HANDOFF.items()}


def to_handoff_motif_id(v1_motif_id: str) -> str:
    """V1 motif id → handoff V1.1 id (identity for the other eight)."""
    return _V1_TO_HANDOFF.get(v1_motif_id, v1_motif_id)


def to_v1_motif_id(motif_id: str) -> str:
    """Handoff V1.1 id → V1 id used by the quiz rules and mapping file."""
    return _HANDOFF_TO_V1.get(motif_id, motif_id)
