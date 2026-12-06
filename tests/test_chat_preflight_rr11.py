"""MirrorGPT chat preflight reads the rr-1.1 published snapshot (issue 4).

Loop patterns come only from the user's own words (locked decision), so the
chat preflight must read the published rr-1.1 snapshot pointer — never the V1
quiz-seeded loop-state table. One GetItem, bounded by a timeout, fail-open to
"no patterns". No patterns never turns into a claim of calm (handoff §14).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import List, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.app.repositories.pattern_snapshot_repo import (
    PatternSnapshotRepo,
    PublishedSnapshot,
)
from src.app.services.mirror_orchestrator import MirrorOrchestrator
from src.app.services.patterns.chat_preflight import load_chat_patterns
from src.app.services.patterns.config import load_scoring_config
from src.app.services.patterns.contract import LoopV11, SnapshotV11
from tests._fakes.fake_dynamodb import FakeAioSession, FakeTable

TABLE = "mc_pattern_snapshots-test"
NOW = datetime(2026, 9, 28, 12, 0, tzinfo=timezone.utc)


def _loop(
    family: str,
    *,
    score: float = 0.75,
    label: str = "high",
    trend: Optional[str] = "rising",
    last_seen: datetime = NOW,
    line: str = "Everything feels like too much at once—start with one breath.",
    tags: Optional[List[str]] = None,
) -> LoopV11:
    return LoopV11(
        loop_family=family,  # type: ignore[arg-type]
        trend_state=trend,  # type: ignore[arg-type]
        trend_status="available" if trend else "insufficient_history",
        intensity_score=score,
        intensity_label=label,  # type: ignore[arg-type]
        last_seen=last_seen,
        recently_changed=False,
        icon_key="water_droplet",
        reflection_line=line,
        action_label="Ease Overwhelm",
        pattern_tags=tags or [],
    )


def _snapshot(loops: List[LoopV11], status: str = "ready") -> SnapshotV11:
    return SnapshotV11(
        snapshot_id="snap_a",
        config_version="rr-1.1",
        generated_at=NOW,
        observed_through=NOW if loops else None,
        status=status,  # type: ignore[arg-type]
        analysis_status="complete",
        motif_session=None,
        loops=loops,
    )


async def _repo_with(
    monkeypatch: pytest.MonkeyPatch, snapshot: Optional[SnapshotV11]
) -> PatternSnapshotRepo:
    monkeypatch.setenv("DYNAMODB_PATTERN_SNAPSHOTS_TABLE", TABLE)
    repo = PatternSnapshotRepo(
        session=FakeAioSession({TABLE: FakeTable(primary_key=["user_id", "sk"])})
    )
    if snapshot is not None:
        published = PublishedSnapshot(
            snapshot=snapshot, content_hash="h", version=1, previous_snapshot_id=None
        )
        assert await repo.publish("u1", published, expected_version=None)
    return repo


# ── load_chat_patterns ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_reads_published_pointer_in_snapshot_order_capped(monkeypatch):
    loops = [
        _loop("overwhelm", score=0.9),
        _loop("grief", score=0.7),
        _loop("pressure", score=0.5, label="medium"),
        _loop("transition", score=0.4, label="medium"),
    ]
    repo = await _repo_with(monkeypatch, _snapshot(loops))

    out = await load_chat_patterns(
        "u1", limit=3, timeout_s=1.0, now=NOW, snapshots=repo
    )

    assert [lp.loop_family for lp in out] == ["overwhelm", "grief", "pressure"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["insufficient_evidence", "stale"])
async def test_no_patterns_when_snapshot_not_ready(monkeypatch, status):
    repo = await _repo_with(monkeypatch, _snapshot([], status=status))
    out = await load_chat_patterns(
        "u1", limit=3, timeout_s=1.0, now=NOW, snapshots=repo
    )
    assert out == []


@pytest.mark.asyncio
async def test_no_patterns_when_no_snapshot_published(monkeypatch):
    repo = await _repo_with(monkeypatch, None)
    out = await load_chat_patterns(
        "u1", limit=3, timeout_s=1.0, now=NOW, snapshots=repo
    )
    assert out == []


@pytest.mark.asyncio
async def test_drops_families_past_freshness_since_last_publish(monkeypatch):
    """The pointer is only rebuilt on read of /echo/snapshot; a family whose
    last evidence is older than freshness_days must not reach chat as active
    (handoff §5: omit on freshness expiry, never manufacture a softening)."""
    fresh_days = load_scoring_config().freshness_days
    loops = [
        _loop("overwhelm", last_seen=NOW - timedelta(days=fresh_days + 1)),
        _loop("grief", last_seen=NOW - timedelta(days=1)),
    ]
    repo = await _repo_with(monkeypatch, _snapshot(loops))

    out = await load_chat_patterns(
        "u1", limit=3, timeout_s=1.0, now=NOW, snapshots=repo
    )

    assert [lp.loop_family for lp in out] == ["grief"]


@pytest.mark.asyncio
async def test_fails_open_on_timeout():
    class Slow:
        async def get_current(self, user_id):
            await asyncio.sleep(5)

    out = await load_chat_patterns(
        "u1", limit=3, timeout_s=0.01, now=NOW, snapshots=Slow()  # type: ignore[arg-type]
    )
    assert out == []


@pytest.mark.asyncio
async def test_fails_open_on_read_error():
    repo = MagicMock()
    repo.get_current = AsyncMock(side_effect=RuntimeError("ddb down"))
    out = await load_chat_patterns(
        "u1", limit=3, timeout_s=1.0, now=NOW, snapshots=repo
    )
    assert out == []


@pytest.mark.asyncio
async def test_zero_limit_skips_the_read():
    repo = MagicMock()
    repo.get_current = AsyncMock()
    assert await load_chat_patterns("u1", limit=0, timeout_s=1.0, snapshots=repo) == []
    repo.get_current.assert_not_called()


# ── orchestrator wiring ──────────────────────────────────────────────────


def _orch() -> MirrorOrchestrator:
    orch = MirrorOrchestrator(dynamodb_service=AsyncMock(), openai_service=MagicMock())
    orch.enable_preflight_patterns = True
    orch.enable_life_anchors = False
    return orch


@pytest.mark.asyncio
async def test_orchestrator_never_reads_v1_loop_state():
    orch = _orch()
    with (
        patch(
            "src.app.repositories.echo_loop_state_repo.EchoLoopStateRepo",
            side_effect=AssertionError("V1 quiz-seeded loop state must not be read"),
        ),
        patch(
            "src.app.services.patterns.chat_preflight.load_chat_patterns",
            new=AsyncMock(return_value=[_loop("grief")]),
        ) as loader,
    ):
        out = await orch._fetch_active_loops("u1")

    assert [lp.loop_family for lp in out] == ["grief"]
    assert loader.await_args is not None
    kwargs = loader.await_args.kwargs
    assert kwargs["limit"] == 3
    assert 0 < kwargs["timeout_s"] <= 1.0


def test_render_uses_rr11_fields_and_configured_line():
    orch = _orch()
    packet = orch._render_preflight_packet(
        [_loop("overwhelm", label="high", tags=["overload"])], None
    )
    assert packet is not None
    text = packet.content
    assert "Active emotional patterns:" in text
    assert "- overwhelm: rising, high intensity." in text
    assert "Everything feels like too much at once—start with one breath." in text
    # Model-generated tags never reach the prompt.
    assert "overload" not in text


def test_render_first_observed_is_not_called_rising():
    orch = _orch()
    packet = orch._render_preflight_packet([_loop("grief", trend=None)], None)
    assert packet is not None
    assert "- grief: first observed, high intensity." in packet.content
    assert "rising" not in packet.content


def test_render_no_patterns_makes_no_calm_claim():
    """No patterns → the pattern section is omitted entirely; nothing says the
    user is calm, settled or improving (handoff §14)."""
    orch = _orch()
    assert orch._render_preflight_packet([], None) is None
    prior = MagicMock(summary="Talked about a move.", open_threads=None)
    packet = orch._render_preflight_packet([], prior)
    assert packet is not None
    lowered = str(packet.content).lower()
    assert "active emotional patterns" not in lowered
    for word in ("calm", "no patterns", "settled", "improv"):
        assert word not in lowered
