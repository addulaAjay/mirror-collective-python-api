"""POST /api/mirrorgpt/chat hands the saved user turn to the capture queue.

Only after the turn is saved, only for user-authored text (an attachment
turn's stored text includes a model-written image description, so it is not
the user's own words), and never at the cost of the chat reply.
"""

from typing import Any, Dict, List
from unittest.mock import AsyncMock, Mock

from src.app.services.patterns.capture.enqueue import get_capture_enqueuer
from tests.test_mirrorgpt_chat_attachment_route import (  # noqa: F401
    an_image,
    build_client,
    post,
    teardown_function,
)

TS = "2026-09-28T12:00:00.123456Z"


class RecordingEnqueuer:
    def __init__(self, result: bool = True):
        self.calls: List[Dict[str, Any]] = []
        self.result = result

    async def enqueue_chat_turn(self, **kwargs: Any) -> bool:
        self.calls.append(kwargs)
        return self.result


def _client(enqueuer: RecordingEnqueuer, save_fails: bool = False):
    from src.app.api.mirrorgpt_routes import get_conversation_service
    from src.app.handler import app

    client, _ = build_client()
    conversation_service = Mock()

    async def save(**kwargs):
        if save_fails:
            raise RuntimeError("ddb down")
        role = kwargs["role"]
        return Mock(message_id=f"{role}-msg", timestamp=TS)

    conversation_service.add_message_with_mirrorgpt_analysis = AsyncMock(
        side_effect=save
    )
    conversation_service.add_message = AsyncMock(side_effect=save)
    app.dependency_overrides[get_conversation_service] = lambda: conversation_service
    app.dependency_overrides[get_capture_enqueuer] = lambda: enqueuer
    return client


def test_saved_text_turn_is_enqueued_by_id():
    enqueuer = RecordingEnqueuer()
    resp = post(_client(enqueuer), message="I feel stretched thin.")
    assert resp.status_code == 200, resp.text
    assert enqueuer.calls == [
        {
            "user_id": "test-user-123",
            "conversation_id": "conv-1",
            "message_id": "user-msg",
            "message_ts": TS,
        }
    ]


def test_attachment_turn_is_not_enqueued():
    enqueuer = RecordingEnqueuer()
    resp = post(_client(enqueuer), message="look", attachments=[an_image()])
    assert resp.status_code == 200, resp.text
    assert enqueuer.calls == []


def test_unsaved_turn_is_not_enqueued_and_chat_still_replies():
    enqueuer = RecordingEnqueuer()
    resp = post(_client(enqueuer, save_fails=True), message="hello")
    assert resp.status_code == 200, resp.text
    assert enqueuer.calls == []


def test_enqueue_failure_does_not_affect_the_reply():
    enqueuer = RecordingEnqueuer(result=False)
    resp = post(_client(enqueuer), message="I feel stretched thin.")
    assert resp.status_code == 200, resp.text
    assert resp.json()["success"] is True
