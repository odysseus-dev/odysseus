"""With a long tool list in a small context, the model still sees what its tools returned."""
import pytest

from src import clean_agent_preview as preview
from src.generation_budget import estimate_request_tokens, estimate_tool_schema_tokens


def tools(tokens):
    listed = []
    while estimate_tool_schema_tokens(listed) < tokens:
        listed.append({"type": "function", "function": {
            "name": f"tool_{len(listed)}", "description": "x" * 1000, "parameters": {"type": "object"}}})
    return listed


def conversation(result):
    return [
        {"role": "system", "content": "You are Ajax."},
        {"role": "user", "content": "Fix the file example.py"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "tool_0", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": result},
    ]


async def sent(messages, limit, tool_tokens, max_tokens=8192):
    seen = []

    class Client:
        def stream(self, method, url, headers, json):
            seen.append(json)

            class Reply:
                status_code = 200

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *args):
                    return False

                def raise_for_status(self):
                    pass

            return Reply()

    request = {"model": "ajax", "messages": messages, "max_tokens": max_tokens, "tools": tools(tool_tokens)}
    async with preview.preview_model_response(
            Client(), "http://local.invalid/v1/chat/completions", {}, request, {"budget_limit": limit}):
        pass
    return seen[0]


@pytest.mark.asyncio
async def test_the_tool_result_stays_when_the_tools_fill_most_of_the_context():
    request = await sent(conversation("def broken(): return 1  # MARKER"), limit=32768, tool_tokens=26000)
    assert "MARKER" in str(request["messages"])
    assert 1024 <= request["max_tokens"] < 8192
    assert estimate_request_tokens(request["messages"], request["tools"]) + request["max_tokens"] <= 32768


@pytest.mark.asyncio
async def test_an_answer_keeps_its_room_when_the_results_are_long():
    request = await sent(conversation("word " * 40000), limit=32768, tool_tokens=26000)
    assert request["max_tokens"] >= 1024


@pytest.mark.asyncio
@pytest.mark.parametrize("limit, tool_tokens", [(131072, 26000), (32768, 2000)])
async def test_nothing_changes_when_there_is_room(limit, tool_tokens):
    messages = conversation("MARKER")
    request = await sent(messages, limit, tool_tokens)
    assert request["max_tokens"] == 8192 and "MARKER" in str(request["messages"])
