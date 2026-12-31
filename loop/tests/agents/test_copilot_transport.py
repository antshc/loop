"""Replies reach the decoder exactly as the agent wrote them."""

from __future__ import annotations

import json

from loop import copilot

REPLY = '{"reason": "' + "long words " * 20 + 'see https://example.com #1"}'


def _stdout(*events: dict[str, object]) -> str:
    return "\n".join(json.dumps(event) for event in events)


def test_default_transport_returns_the_reply_unrendered() -> None:
    assert copilot.transport.args == ("--output-format", "json")
    delta = {"type": "assistant.message_delta", "data": {"deltaContent": REPLY}}

    assert copilot.transport.decode(_stdout(delta)).text == REPLY


def test_reply_delivered_only_by_task_complete_is_kept() -> None:
    done = {"type": "session.task_complete", "data": {"summary": REPLY}}

    assert copilot.transport.decode(_stdout(done)).text.strip() == REPLY
