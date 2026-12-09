"""Snapshot identity: content hash and immutable snapshot ids (handoff §7, §13).

Pure functions.

* ``content_hash`` covers what the evidence says: config + content versions,
  status, observed_through and each loop's family/trend/score/labels/copy/tags.
  It excludes per-read overlays (``motif_session``, ``analysis_status``), the
  build time (``generated_at``) and ``recently_changed`` (which is derived from
  the previous version, not from the evidence).
* ``snapshot_id`` chains the hash with the previous snapshot id. Two
  publishers building the same evidence on the same predecessor get the same
  id (so a lost race converges), while a return to an earlier state (A → B →
  A) gets a fresh id: ids are never recycled, so "is this id current?" is an
  exact staleness check for practice recommendation.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, Optional

from .contract import SnapshotV11

_ID_HEX = 24
_LOOP_EXCLUDE = {"recently_changed", "scoring_context"}


def content_hash(snapshot: SnapshotV11, content_version: str) -> str:
    material: Dict[str, Any] = {
        "config_version": snapshot.config_version,
        "content_version": content_version,
        "status": snapshot.status,
        "observed_through": (
            snapshot.observed_through.isoformat() if snapshot.observed_through else None
        ),
        "loops": [
            loop.model_dump(mode="json", exclude=_LOOP_EXCLUDE)
            for loop in snapshot.loops
        ],
    }
    canonical = json.dumps(material, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def snapshot_id(user_id: str, previous_id: Optional[str], digest: str) -> str:
    chain = f"{user_id}\n{previous_id or ''}\n{digest}"
    return "snap_" + hashlib.sha256(chain.encode("utf-8")).hexdigest()[:_ID_HEX]
