"""Phase 1 — Memory Preflight: Echo Map patterns + recent summary in chat.

Covers the preflight builder (`_load_memory_preflight`), its fetch/render
helpers, and the injection into `process_mirror_chat` (prepended to history on
every turn, gated by MIRRORGPT_PREFLIGHT_PATTERNS).
See docs/MIRRORGPT_MEMORY_PLAN.md Phase 1.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.app.models.conversation import Conversation
from src.app.models.life_anchor import LifeAnchor
from src.app.services.mirror_orchestrator import (
    _PREFLIGHT_MAX_CHARS,
    MirrorOrchestrator,
)
from src.app.services.openai_service import ChatMessage
from src.app.services.patterns.contract import LoopV11

# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def _make_orchestrator(
    *, preflight: bool = True, life_anchors: bool = False
) -> MirrorOrchestrator:
    orch = MirrorOrchestrator(dynamodb_service=AsyncMock(), openai_service=MagicMock())
    # Flags are read from env in __init__; set explicitly for deterministic tests.
    orch.enable_preflight_patterns = preflight
    orch.enable_life_anchors = life_anchors
    return orch


def _anchor(
    anchor_id: str = "a1",
    *,
    anchor_type: str = "loss",
    title: str = "User's wife passed away",
    reflection_use: str = "when_relevant",
    emotional_weight: str = "sacred",
    relationship: Optional[str] = "wife",
    tone_guidance: Optional[list] = None,
) -> LifeAnchor:
    return LifeAnchor(
        user_id="user-1",
        anchor_id=anchor_id,
        anchor_type=anchor_type,
        title=title,
        reflection_use=reflection_use,
        emotional_weight=emotional_weight,
        relationship=relationship,
        tone_guidance=tone_guidance or [],
    )


def _loop(
    family: str,
    *,
    tone: Optional[str] = "rising",
    score: float = 0.7,
    label: str = "high",
) -> LoopV11:
    return LoopV11(
        loop_family=family,  # type: ignore[arg-type]
        trend_state=tone,  # type: ignore[arg-type]
        trend_status="available" if tone else "insufficient_history",
        intensity_score=score,
        intensity_label=label,  # type: ignore[arg-type]
        last_seen=datetime.now(timezone.utc),
        recently_changed=False,
        icon_key="icon",
        reflection_line=f"{family} line.",
        action_label="Act",
        pattern_tags=[],
    )


def _conv(
    conv_id: str,
    *,
    summary: Optional[str] = None,
    threads: Optional[list] = None,
) -> Conversation:
    return Conversation(
        conversation_id=conv_id,
        user_id="user-1",
        summary=summary,
        open_threads=threads,
        last_message_at="2026-07-01T00:00:00Z",
    )


# --------------------------------------------------------------------------
# _load_memory_preflight — flag gating
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_preflight_none_and_no_db_when_flag_off():
    """Flag off → returns None instantly without touching the snapshot."""
    orch = _make_orchestrator(preflight=False)

    with patch("src.app.services.patterns.chat_preflight.load_chat_patterns") as loader:
        result = await orch._load_preflight_data("user-1", "c-1")

    assert result is None
    loader.assert_not_called()


# --------------------------------------------------------------------------
# _load_memory_preflight — happy path
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_preflight_packet_includes_patterns_and_summary():
    orch = _make_orchestrator(preflight=True)
    loops = [_loop("grief", tone="rising", score=0.8, label="high")]
    prior = _conv(
        "c-old",
        summary="Processing a recent loss.",
        threads=["hasn't told family"],
    )

    with (
        patch(
            "src.app.services.patterns.chat_preflight.load_chat_patterns",
            new_callable=AsyncMock,
        ) as loader,
        patch("src.app.services.conversation_service.ConversationService") as cs_cls,
    ):
        loader.return_value = loops
        cs = AsyncMock()
        cs.get_recent_conversations.return_value = [prior]
        cs_cls.return_value = cs

        data = await orch._load_preflight_data("user-1", "c-current")

    assert data is not None
    loops_out, prior_out, _ = data
    result = orch._render_preflight_packet(loops_out, prior_out)

    assert isinstance(result, ChatMessage)
    assert result.role == "system"
    assert "background only" in str(result.content).lower()
    assert "grief" in result.content
    # The snapshot's configured reflection line is appended.
    assert "grief line." in result.content
    # Tier 2 recent summary + open thread.
    assert "Processing a recent loss." in result.content
    assert "hasn't told family" in result.content


@pytest.mark.asyncio
async def test_preflight_degrades_to_summary_when_loops_fail():
    """A loop-store failure must not break the packet — the recent summary
    still comes through (degrade, don't crash)."""
    orch = _make_orchestrator(preflight=True)
    prior = _conv("c-old", summary="Recent reflection about change.")

    with (
        patch(
            "src.app.services.patterns.chat_preflight.load_chat_patterns",
            new_callable=AsyncMock,
        ) as loader,
        patch("src.app.services.conversation_service.ConversationService") as cs_cls,
    ):
        loader.side_effect = RuntimeError("ddb down")
        cs = AsyncMock()
        cs.get_recent_conversations.return_value = [prior]
        cs_cls.return_value = cs

        data = await orch._load_preflight_data("user-1", "c-current")

    assert data is not None
    loops_out, prior_out, _ = data
    assert loops_out == []  # loop fetch failed → empty, not raised
    result = orch._render_preflight_packet(loops_out, prior_out)

    assert result is not None
    assert "Recent reflection about change." in result.content
    assert "Active emotional patterns" not in result.content


@pytest.mark.asyncio
async def test_preflight_none_when_no_patterns_and_no_summary():
    orch = _make_orchestrator(preflight=True)

    with (
        patch(
            "src.app.services.patterns.chat_preflight.load_chat_patterns",
            new_callable=AsyncMock,
        ) as loader,
        patch("src.app.services.conversation_service.ConversationService") as cs_cls,
    ):
        loader.return_value = []
        cs = AsyncMock()
        cs.get_recent_conversations.return_value = []
        cs_cls.return_value = cs

        data = await orch._load_preflight_data("user-1", "c-current")

    assert data == ([], None, [])
    assert orch._render_preflight_packet(*data) is None


# --------------------------------------------------------------------------
# _fetch_active_loops — delegates to the rr-1.1 snapshot reader
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fetch_active_loops_returns_rr11_snapshot_loops():
    orch = _make_orchestrator(preflight=True)
    rows = [_loop("grief", score=0.9), _loop("transition", score=0.7)]

    with patch(
        "src.app.services.patterns.chat_preflight.load_chat_patterns",
        new_callable=AsyncMock,
    ) as loader:
        loader.return_value = rows
        active = await orch._fetch_active_loops("user-1")

    assert [lp.loop_family for lp in active] == ["grief", "transition"]
    assert loader.await_args is not None
    assert loader.await_args.args == ("user-1",)


# --------------------------------------------------------------------------
# _render_preflight_packet — pure rendering
# --------------------------------------------------------------------------


def test_render_none_when_nothing_to_say():
    orch = _make_orchestrator(preflight=True)
    assert orch._render_preflight_packet([], None) is None


def test_render_hard_caps_length():
    orch = _make_orchestrator(preflight=True)
    prior = _conv("c-old", summary="x" * 5000)

    packet = orch._render_preflight_packet([], prior)

    assert packet is not None
    assert len(packet.content) <= _PREFLIGHT_MAX_CHARS


# --------------------------------------------------------------------------
# process_mirror_chat — injection on every turn
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_process_mirror_chat_prepends_packet_even_with_history():
    """Unlike the carrier, the preflight packet is injected on EVERY turn —
    including when the conversation already has turns — and lands first."""
    from src.app.models.conversation import ConversationMessage

    orch = _make_orchestrator(preflight=True)
    orch.dynamodb_service.get_user_archetype_profile = AsyncMock(  # type: ignore[method-assign]
        return_value=None
    )
    orch.dynamodb_service.save_user_archetype_profile = AsyncMock(  # type: ignore[method-assign]
        return_value={}
    )

    # Non-empty history → carrier does NOT fire → Tier 2 is not suppressed.
    orch._load_preflight_data = AsyncMock(  # type: ignore[method-assign]
        return_value=([_loop("grief", tone="rising")], None, [])
    )

    existing_turns = [
        ConversationMessage(
            message_id="m1",
            conversation_id="c-current",
            role="user",
            content="earlier user msg",
            timestamp="2026-05-09T00:00:00Z",
        ),
        ConversationMessage(
            message_id="m2",
            conversation_id="c-current",
            role="assistant",
            content="earlier assistant reply",
            timestamp="2026-05-09T00:00:01Z",
        ),
    ]

    captured: dict = {}

    async def fake_generate_enhanced(
        *, user_message, analysis_result, change_analysis, user_context, history
    ):
        captured["history"] = history
        return "generated reply"

    orch.response_generator.generate_enhanced_response = AsyncMock(  # type: ignore[method-assign]
        side_effect=fake_generate_enhanced
    )

    with patch(
        "src.app.services.conversation_service.ConversationService"
    ) as mock_cs_class:
        mock_cs = AsyncMock()
        mock_cs_class.return_value = mock_cs
        mock_cs.get_conversation_history.return_value = existing_turns
        mock_cs.get_user_mirrorgpt_signals.return_value = []

        result = await orch.process_mirror_chat(
            user_id="user-1",
            message="continuing the thread",
            session_id="sess-1",
            conversation_id="c-current",
            use_enhanced_response=True,
        )

    assert result["success"] is True
    history = captured["history"]
    # Packet is first, then the real turns.
    assert history[0].role == "system"
    assert "grief" in history[0].content
    assert len(history) == 3
    assert history[1].content == "earlier user msg"


@pytest.mark.asyncio
async def test_process_mirror_chat_suppresses_tier2_summary_when_carrier_fires():
    """On an empty-history turn the carrier injects the recent summary; the
    preflight packet must then carry patterns ONLY (no duplicate summary)."""
    orch = _make_orchestrator(preflight=True)
    orch.dynamodb_service.get_user_archetype_profile = AsyncMock(  # type: ignore[method-assign]
        return_value=None
    )
    orch.dynamodb_service.save_user_archetype_profile = AsyncMock(  # type: ignore[method-assign]
        return_value={}
    )

    prior = _conv(
        "c-prior",
        summary="Working through a job change.",
        threads=["hasn't told the manager"],
    )

    captured: dict = {}

    async def fake_generate_enhanced(
        *, user_message, analysis_result, change_analysis, user_context, history
    ):
        captured["history"] = history
        return "generated reply"

    orch.response_generator.generate_enhanced_response = AsyncMock(  # type: ignore[method-assign]
        side_effect=fake_generate_enhanced
    )

    with (
        patch(
            "src.app.services.conversation_service.ConversationService"
        ) as mock_cs_class,
        patch(
            "src.app.services.patterns.chat_preflight.load_chat_patterns",
            new_callable=AsyncMock,
        ) as loader,
    ):
        mock_cs = AsyncMock()
        mock_cs_class.return_value = mock_cs
        mock_cs.get_conversation_history.return_value = []  # empty → carrier fires
        mock_cs.get_user_mirrorgpt_signals.return_value = []
        mock_cs.get_recent_conversations.return_value = [prior]
        loader.return_value = [_loop("grief", tone="rising")]

        result = await orch.process_mirror_chat(
            user_id="user-1",
            message="thinking about that job thing again",
            session_id="sess-1",
            conversation_id="c-new",
            use_enhanced_response=True,
        )

    assert result["success"] is True
    history = captured["history"]
    # [preflight_packet(patterns only), carrier(summary)]
    packet, carrier = history[0], history[1]
    assert "grief" in packet.content
    assert "Recent reflection" not in packet.content  # Tier 2 suppressed
    assert "Working through a job change." in carrier.content
    # The summary text appears exactly once across the whole context.
    combined = packet.content + carrier.content
    assert combined.count("Working through a job change.") == 1


@pytest.mark.asyncio
async def test_process_mirror_chat_no_packet_when_flag_off():
    """Flag off → no packet in history (empty new conversation stays empty)."""
    orch = _make_orchestrator(preflight=False)
    orch.dynamodb_service.get_user_archetype_profile = AsyncMock(  # type: ignore[method-assign]
        return_value=None
    )
    orch.dynamodb_service.save_user_archetype_profile = AsyncMock(  # type: ignore[method-assign]
        return_value={}
    )

    captured: dict = {}

    async def fake_generate_enhanced(
        *, user_message, analysis_result, change_analysis, user_context, history
    ):
        captured["history"] = history
        return "generated reply"

    orch.response_generator.generate_enhanced_response = AsyncMock(  # type: ignore[method-assign]
        side_effect=fake_generate_enhanced
    )

    with patch(
        "src.app.services.conversation_service.ConversationService"
    ) as mock_cs_class:
        mock_cs = AsyncMock()
        mock_cs_class.return_value = mock_cs
        mock_cs.get_conversation_history.return_value = []
        mock_cs.get_user_mirrorgpt_signals.return_value = []
        mock_cs.get_recent_conversations.return_value = []  # no carrier either

        result = await orch.process_mirror_chat(
            user_id="user-1",
            message="hello",
            session_id="sess-1",
            conversation_id="c-new",
            use_enhanced_response=True,
        )

    assert result["success"] is True
    assert captured["history"] == []


# --------------------------------------------------------------------------
# Life Anchors injection (Phase 2C)
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fetch_active_anchors_empty_when_flag_off():
    orch = _make_orchestrator(preflight=True, life_anchors=False)
    with patch("src.app.repositories.life_anchor_repo.LifeAnchorRepo") as repo_cls:
        out = await orch._fetch_active_anchors("user-1")
    assert out == []
    repo_cls.assert_not_called()


@pytest.mark.asyncio
async def test_fetch_active_anchors_drops_never_and_orders_always_first():
    orch = _make_orchestrator(preflight=False, life_anchors=True)
    anchors = [
        _anchor("a-when", reflection_use="when_relevant"),
        _anchor("a-never", reflection_use="never"),
        _anchor("a-always", reflection_use="always_consider"),
    ]
    with patch("src.app.repositories.life_anchor_repo.LifeAnchorRepo") as repo_cls:
        repo = AsyncMock()
        repo.list_active_for_user.return_value = anchors
        repo_cls.return_value = repo
        out = await orch._fetch_active_anchors("user-1")

    ids = [a.anchor_id for a in out]
    assert "a-never" not in ids
    assert ids[0] == "a-always"  # always_consider ranked first
    assert set(ids) == {"a-always", "a-when"}


def test_render_packet_puts_anchors_first_with_guidance():
    orch = _make_orchestrator(life_anchors=True)
    anchors = [
        _anchor(
            "a1",
            anchor_type="loss",
            title="User's wife passed away",
            relationship="wife",
            emotional_weight="sacred",
            tone_guidance=["Do not say time heals everything."],
        )
    ]
    packet = orch._render_preflight_packet([], None, anchors)
    assert packet is not None
    assert "Life anchors" in packet.content
    assert "User's wife passed away" in packet.content
    assert "relationship: wife" in packet.content
    assert "sacred" in packet.content
    assert "Do not say time heals everything." in packet.content


@pytest.mark.asyncio
async def test_load_preflight_runs_when_only_life_anchors_flag_on():
    orch = _make_orchestrator(preflight=False, life_anchors=True)
    with (
        patch("src.app.repositories.life_anchor_repo.LifeAnchorRepo") as la_cls,
        patch("src.app.services.patterns.chat_preflight.load_chat_patterns") as loader,
    ):
        la = AsyncMock()
        la.list_active_for_user.return_value = [_anchor("a1")]
        la_cls.return_value = la

        data = await orch._load_preflight_data("user-1", "c-current")

    assert data is not None
    loops, prior, anchors = data
    assert loops == []  # patterns flag off → loops not fetched
    assert [a.anchor_id for a in anchors] == ["a1"]
    loader.assert_not_called()


@pytest.mark.asyncio
async def test_process_mirror_chat_injects_anchors_when_enabled():
    from src.app.models.conversation import ConversationMessage

    orch = _make_orchestrator(preflight=False, life_anchors=True)
    orch.dynamodb_service.get_user_archetype_profile = AsyncMock(  # type: ignore[method-assign]
        return_value=None
    )
    orch.dynamodb_service.save_user_archetype_profile = AsyncMock(  # type: ignore[method-assign]
        return_value={}
    )
    orch._load_preflight_data = AsyncMock(  # type: ignore[method-assign]
        return_value=([], None, [_anchor("a1", title="User's wife passed away")])
    )

    existing = [
        ConversationMessage(
            message_id="m1",
            conversation_id="c1",
            role="user",
            content="earlier message",
            timestamp="2026-05-09T00:00:00Z",
        ),
    ]
    captured: dict = {}

    async def fake_gen(
        *, user_message, analysis_result, change_analysis, user_context, history
    ):
        captured["history"] = history
        return "reply"

    orch.response_generator.generate_enhanced_response = AsyncMock(  # type: ignore[method-assign]
        side_effect=fake_gen
    )

    with patch("src.app.services.conversation_service.ConversationService") as cs_cls:
        cs = AsyncMock()
        cs_cls.return_value = cs
        cs.get_conversation_history.return_value = existing
        cs.get_user_mirrorgpt_signals.return_value = []

        result = await orch.process_mirror_chat(
            user_id="user-1",
            message="hi",
            session_id="s1",
            conversation_id="c1",
            use_enhanced_response=True,
        )

    assert result["success"] is True
    history = captured["history"]
    assert history[0].role == "system"
    assert "User's wife passed away" in history[0].content
