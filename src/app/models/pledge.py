"""Domain models for Mirror Pledge V2: quarterly cycles and votes.

``pledge-cycles`` (PK ``cycle_id``) holds one row per quarter: its vote
window, a snapshot of the candidate causes with their partner and the
partner-agreement reference, and — written only when results are published
— the winner and the tallies. The donation record (amount, status, the date
it was sent, and whether the partner's receipt is in) is entered by an
operator once the money has moved. ``donation_sent_at`` and
``donation_receipt_status`` arrived in pledge-1.1; rows written before then
simply lack them.

``pledge-votes`` (PK ``cycle_id``, SK ``user_id``) holds one row per user
per cycle. Its key *is* the one-vote rule: a conditional put on it cannot
succeed twice.

Cycles whose id starts with ``test-`` are production smoke tests and are
ignored by real queries. Timestamps are ISO-8601 UTC strings (``...Z``),
which compare correctly as strings.

Both models are frozen and validate on construction, so an invalid row can
neither be written nor silently read back.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Dict, Mapping, Optional, Tuple

TEST_CYCLE_PREFIX = "test-"
DONATION_STATUSES = ("pending", "completed")
RECEIPT_STATUSES = ("pending", "received")

_CAUSE_ID = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _require(value: Any, name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} is required")


@dataclass(frozen=True)
class PledgeCandidate:
    """One cause on a cycle's ballot, with the partner that would receive it.

    ``partner_agreement_ref`` points at the signed agreement with the partner
    (charity consent / co-venturer contract); a candidate without one cannot
    be put on a ballot.
    """

    cause_id: str
    partner_name: str
    partner_agreement_ref: str

    def __post_init__(self) -> None:
        if not isinstance(self.cause_id, str) or not _CAUSE_ID.match(self.cause_id):
            raise ValueError(f"malformed cause_id: {self.cause_id!r}")
        _require(self.partner_name, "partner_name")
        _require(self.partner_agreement_ref, "partner_agreement_ref")

    def to_dict(self) -> Dict[str, str]:
        return {
            "cause_id": self.cause_id,
            "partner_name": self.partner_name,
            "partner_agreement_ref": self.partner_agreement_ref,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "PledgeCandidate":
        return cls(
            cause_id=data.get("cause_id", ""),
            partner_name=data.get("partner_name", ""),
            partner_agreement_ref=data.get("partner_agreement_ref", ""),
        )


@dataclass(frozen=True)
class PledgeCycle:
    """One row of ``pledge-cycles``."""

    cycle_id: str
    label: str
    vote_opens_at: str
    vote_closes_at: str
    candidates: Tuple[PledgeCandidate, ...]
    results_published_at: Optional[str] = None
    winner_cause_id: Optional[str] = None
    tallies: Optional[Mapping[str, int]] = None
    donation_amount_cents: Optional[int] = None
    donation_status: Optional[str] = None
    # UTC ISO-8601; only on a completed donation.
    donation_sent_at: Optional[str] = None
    # "pending" | "received"; only once a donation is recorded.
    donation_receipt_status: Optional[str] = None
    # None means "derive from the id"; an explicit value must agree with it.
    is_test: Optional[bool] = None
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)

    def __post_init__(self) -> None:
        _require(self.cycle_id, "cycle_id")
        _require(self.label, "label")
        _require(self.vote_opens_at, "vote_opens_at")
        _require(self.vote_closes_at, "vote_closes_at")
        if self.vote_closes_at <= self.vote_opens_at:
            raise ValueError("vote_closes_at must be after vote_opens_at")

        prefixed = self.cycle_id.startswith(TEST_CYCLE_PREFIX)
        if self.is_test is None:
            object.__setattr__(self, "is_test", prefixed)
        elif bool(self.is_test) != prefixed:
            raise ValueError(
                f"is_test must match the {TEST_CYCLE_PREFIX!r} cycle id prefix"
            )

        object.__setattr__(self, "candidates", tuple(self.candidates))
        if not self.candidates:
            raise ValueError("a cycle needs at least one candidate")
        ids = [c.cause_id for c in self.candidates]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate cause_id among candidates")

        if self.winner_cause_id is not None and self.winner_cause_id not in ids:
            raise ValueError("winner_cause_id is not a candidate")
        if self.tallies is not None:
            unknown = set(self.tallies) - set(ids)
            if unknown:
                raise ValueError(f"tallies for non-candidates: {sorted(unknown)}")
            if any(not isinstance(n, int) or n < 0 for n in self.tallies.values()):
                raise ValueError("tallies must be non-negative integers")
            object.__setattr__(self, "tallies", dict(self.tallies))

        validate_donation(self.donation_amount_cents, self.donation_status, True)
        validate_donation_record(
            self.donation_status, self.donation_sent_at, self.donation_receipt_status
        )

    @property
    def candidate_ids(self) -> Tuple[str, ...]:
        return tuple(c.cause_id for c in self.candidates)

    def to_dynamodb_item(self) -> Dict[str, Any]:
        """Absent values are omitted, not stored as NULL, so conditions such
        as ``attribute_not_exists(results_published_at)`` hold."""
        item: Dict[str, Any] = {
            "cycle_id": self.cycle_id,
            "label": self.label,
            "vote_opens_at": self.vote_opens_at,
            "vote_closes_at": self.vote_closes_at,
            "candidates": [c.to_dict() for c in self.candidates],
            "is_test": bool(self.is_test),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }
        optional = {
            "results_published_at": self.results_published_at,
            "winner_cause_id": self.winner_cause_id,
            "tallies": dict(self.tallies) if self.tallies is not None else None,
            "donation_amount_cents": self.donation_amount_cents,
            "donation_status": self.donation_status,
            "donation_sent_at": self.donation_sent_at,
            "donation_receipt_status": self.donation_receipt_status,
        }
        item.update({k: v for k, v in optional.items() if v is not None})
        return item

    @classmethod
    def from_dynamodb_item(cls, item: Mapping[str, Any]) -> "PledgeCycle":
        """``item`` must already be through ``from_ddb`` (no Decimals)."""
        tallies = item.get("tallies")
        return cls(
            cycle_id=item.get("cycle_id", ""),
            label=item.get("label", ""),
            vote_opens_at=item.get("vote_opens_at", ""),
            vote_closes_at=item.get("vote_closes_at", ""),
            candidates=tuple(
                PledgeCandidate.from_dict(c) for c in item.get("candidates") or ()
            ),
            results_published_at=item.get("results_published_at"),
            winner_cause_id=item.get("winner_cause_id"),
            tallies={k: int(v) for k, v in tallies.items()} if tallies else tallies,
            donation_amount_cents=item.get("donation_amount_cents"),
            donation_status=item.get("donation_status"),
            donation_sent_at=item.get("donation_sent_at"),
            donation_receipt_status=item.get("donation_receipt_status"),
            is_test=item.get("is_test"),
            created_at=item.get("created_at") or utc_now_iso(),
            updated_at=item.get("updated_at") or utc_now_iso(),
        )

    def with_changes(self, **changes: Any) -> "PledgeCycle":
        return replace(self, **changes)


def validate_donation(
    amount_cents: Optional[int], status: Optional[str], allow_none: bool
) -> None:
    """Shared by the model and ``PledgeCycleRepo.update_donation``."""
    if amount_cents is None and status is None and allow_none:
        return
    if status not in DONATION_STATUSES:
        raise ValueError(f"donation_status must be one of {DONATION_STATUSES}")
    if (
        isinstance(amount_cents, bool)
        or not isinstance(amount_cents, int)
        or amount_cents < 0
    ):
        raise ValueError("donation_amount_cents must be a non-negative integer")


def validate_donation_record(
    status: Optional[str], sent_at: Optional[str], receipt_status: Optional[str]
) -> None:
    """The date sent exists only for a completed donation; a receipt status
    only once a donation is recorded. Shared with ``update_donation``."""
    if sent_at is not None:
        if status != "completed":
            raise ValueError("donation_sent_at is only set on a completed donation")
        _require_utc_timestamp(sent_at, "donation_sent_at")
    if receipt_status is not None:
        if status is None:
            raise ValueError("donation_receipt_status needs a recorded donation")
        if receipt_status not in RECEIPT_STATUSES:
            raise ValueError(
                f"donation_receipt_status must be one of {RECEIPT_STATUSES}"
            )


def _require_utc_timestamp(value: Any, name: str) -> None:
    _require(value, name)
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{name} is not an ISO-8601 timestamp: {value!r}") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{name} has no UTC offset: {value!r}")


@dataclass(frozen=True)
class PledgeVote:
    """One row of ``pledge-votes``: this user's vote in this cycle."""

    cycle_id: str
    user_id: str
    cause_id: str
    created_at: str = field(default_factory=utc_now_iso)

    def __post_init__(self) -> None:
        _require(self.cycle_id, "cycle_id")
        _require(self.user_id, "user_id")
        _require(self.cause_id, "cause_id")
        _require(self.created_at, "created_at")

    def to_dynamodb_item(self) -> Dict[str, Any]:
        return {
            "cycle_id": self.cycle_id,
            "user_id": self.user_id,
            "cause_id": self.cause_id,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dynamodb_item(cls, item: Mapping[str, Any]) -> "PledgeVote":
        return cls(
            cycle_id=item.get("cycle_id", ""),
            user_id=item.get("user_id", ""),
            cause_id=item.get("cause_id", ""),
            created_at=item.get("created_at", ""),
        )
