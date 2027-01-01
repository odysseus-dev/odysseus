"""The topic of a message reaches Ajax beside that message, so a new topic keeps the chat's prompt cache."""
import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from src import clean_agent_preview as preview
from src.agent_runtime.context_resolution import ContextEvidence, ContextResolution
from src.tool_policy import ToolPolicy
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
from src.turn_contract import resolve_turn_contract

ENDPOINT = "http://model.invalid/v1/chat/completions"
EARLIER = [
    {"role": "user", "content": "What is on my calendar tomorrow?"},
    {"role": "assistant", "content": "You have a dentist appointment at 9."},
]


def _sent(monkeypatch, message, earlier=()):
    """The messages the real engine sends the model for `message`."""
    requests = []

    @asynccontextmanager
    async def model(client, endpoint_url, headers, request, recovery, omit_max_tokens=False):
        requests.append(json.loads(json.dumps(request)))

        class Response:
            status_code = 200

            def raise_for_status(self):
                pass

            async def aiter_lines(self):
                yield "data: " + json.dumps({"choices": [{"index": 0, "delta": {"content": "Done."}, "finish_reason": "stop"}]})
                yield "data: [DONE]"

        yield Response()

    monkeypatch.setattr(preview, "preview_model_response", model)
    messages = [*earlier, {"role": "user", "content": message}]
    contract = resolve_turn_contract(
        capabilities={"calendar", "notes"}, schemas=FUNCTION_TOOL_SCHEMAS, policy=ToolPolicy())

    async def run():
        async for _ in preview.stream_preview(
                endpoint_url=ENDPOINT, model="Ajax", messages=messages, headers={}, turn_contract=contract,
                session_id=None, owner="tester", disabled_tools=set(), tool_policy=None, max_rounds=1,
                history_session=SimpleNamespace(history=messages),
                context_resolution=ContextResolution(
                    32768, ContextEvidence.OPERATOR_DECLARED, "test", endpoint_url=ENDPOINT, model="Ajax")):
            pass

    asyncio.run(run())
    return requests[0]["messages"]


@pytest.mark.parametrize("message, topic", [
    ("Add a note titled Keyboard", "notes"),
    ("Write a python function that parses ISO dates", "shell_files"),
    ("Explain how ocean tides work", None),
])
def test_a_new_topic_leaves_everything_before_the_message_unchanged(monkeypatch, message, topic):
    before = _sent(monkeypatch, EARLIER[0]["content"])
    after = _sent(monkeypatch, message, EARLIER)
    assert after[0] == before[0]
    assert [m["content"] for m in after[1:3]] == [m["content"] for m in EARLIER]
    assert after[-1]["content"] == message
    focus = f"Current request focus: {topic}." if topic else "Current request focus"
    assert (focus in after[-2]["content"]) is bool(topic)


def test_a_short_follow_up_keeps_the_topic_it_continues(monkeypatch):
    sent = _sent(monkeypatch, "And what about friday?", EARLIER)
    assert "Current request focus: calendar." in sent[-2]["content"]
