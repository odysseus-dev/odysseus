"""Ajax answers a question about a listed item; only a plain list request ends with the list."""
import asyncio
import json
from contextlib import asynccontextmanager

import pytest

from src import clean_agent_preview as preview
from src.agent_runtime.context_resolution import ContextEvidence, ContextResolution
from src.tool_policy import ToolPolicy
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
from src.turn_contract import resolve_turn_contract

ENDPOINT = "http://model.invalid/v1/chat/completions"
UID = "11111111-2222-4333-8444-555555555555"
TASK = {"name": "Backup", "id": UID, "status": "active", "details": "active, daily, 03:00"}
# kind: capability, tool, list call, its result, the call that opens the item, its result, question, plain request
KINDS = {
    "calendar": (
        "calendar", "manage_calendar", {"action": "list_events"},
        {"response": "Found 1 event(s) between 2027-01-04 and 2027-01-11:\n"
                     f"- 2027-01-05 (all day): [Dentist](#event-{UID}) (Personal)\n"
                     "    Bring the blue insurance card"},
        None, None,
        "What do I need to bring to my dentist appointment this week?", "What's on my calendar this week?"),
    "notes": (
        "notes", "manage_notes", {"action": "list"},
        {"results": f"- [{UID}] **Router**"},
        {"action": "view", "id": UID}, {"response": "The wifi password is plum-42"},
        "What is the wifi password in my Router note?", "Show my notes"),
    "documents": (
        "documents", "manage_documents", {"action": "list"},
        {"response": "Found 1 document(s), sorted most-recent first. Click a title to open:\n"
                     f"- [Garage notes](#document-{UID}) — text, 26 chars, updated just now"},
        {"action": "read", "document_id": UID}, {"response": "The door code is 4471"},
        "What is the door code in my Garage notes document?", "List my documents"),
    "memory": (
        "memory", "manage_memory", {"action": "list"},
        {"results": "Found 1 memory entries:\n\n- [fact] `11111111` — My sister is called Ana"},
        None, None,
        "What is my sister's name according to my memories?", "Show my memories"),
    "tasks": (
        "tasks", "manage_tasks", {"action": "list"},
        {"response": f"Found 1 tasks:\n1. Backup ({UID}) — active, daily, 03:00", "task_rows": [TASK]},
        None, None,
        "What does my Backup task do?", "What tasks do I have?"),
    "skills": (
        "skills", "manage_skills", {"action": "list"},
        {"response": "## Published\n- **pdf-forms** (office): Fill PDF forms"},
        {"action": "view", "name": "pdf-forms"}, {"response": "Open the form, then fill each field"},
        "How does my pdf-forms skill fill a form?", "Show my skills"),
}


def _turn(monkeypatch, kind, message, *, max_rounds=8, return_events=False):
    """Run the real engine loop with a scripted model and scripted tool results."""
    capability, tool, list_args, listed, open_args, opened, _question, _plain = KINDS[kind]
    script = [(list_args, listed)] + ([(open_args, opened)] if open_args else [])
    requests, ran = [], []

    @asynccontextmanager
    async def model(client, endpoint_url, headers, request, recovery, omit_max_tokens=False):
        step = len(requests)
        requests.append(request)
        if step < len(script) and request.get("tools"):
            delta = {"tool_calls": [{"index": 0, "id": f"call{step}", "type": "function", "function": {
                "name": tool, "arguments": json.dumps(script[step][0])}}]}
        else:
            delta = {"content": "MODEL ANSWER"}

        class Response:
            status_code = 200

            def raise_for_status(self):
                pass

            async def aiter_lines(self):
                yield "data: " + json.dumps({"choices": [{"index": 0, "delta": delta}]})
                yield "data: " + json.dumps({"choices": [{
                    "index": 0, "delta": {}, "finish_reason": "tool_calls" if "tool_calls" in delta else "stop"}]})
                yield "data: [DONE]"

        yield Response()

    async def execute(block, *args, **kwargs):
        arguments, result = script[len(ran)]
        assert arguments["action"] in block.content
        ran.append(arguments["action"])
        return tool, {**result, "exit_code": 0}

    monkeypatch.setattr(preview, "preview_model_response", model)
    monkeypatch.setattr(preview, "execute_tool_block", execute)
    contract = resolve_turn_contract(
        capabilities={capability}, schemas=FUNCTION_TOOL_SCHEMAS, policy=ToolPolicy())

    async def run():
        return [chunk async for chunk in preview.stream_preview(
            endpoint_url=ENDPOINT, model="Ajax",
            messages=[{"role": "user", "content": message}], headers={}, turn_contract=contract,
            session_id=None, owner="tester", disabled_tools=set(), tool_policy=None, max_rounds=max_rounds,
            context_resolution=ContextResolution(
                32768, ContextEvidence.OPERATOR_DECLARED, "test", endpoint_url=ENDPOINT, model="Ajax"))]

    text = ""
    events = []
    for chunk in asyncio.run(run()):
        if chunk.startswith("data: {"):
            data = json.loads(chunk[6:])
            events.append(data)
            if data.get("type") == "final_response":
                text = data["content"]
            elif isinstance(data.get("delta"), str) and not data.get("thinking"):
                text += data["delta"]
    return (text, requests, ran, events) if return_events else (text, requests, ran)


@pytest.mark.parametrize("kind", KINDS)
def test_a_question_is_answered_by_the_model(monkeypatch, kind):
    text, requests, ran = _turn(monkeypatch, kind, KINDS[kind][6])
    opens_item = KINDS[kind][4]
    assert text == "MODEL ANSWER"
    assert ran == [KINDS[kind][2]["action"]] + ([opens_item["action"]] if opens_item else [])
    # The step after the list still has the tool that opens the item.
    assert KINDS[kind][1] in {tool["function"]["name"] for tool in requests[1]["tools"]}


@pytest.mark.parametrize("kind", KINDS)
def test_a_plain_list_request_ends_with_the_linked_list(monkeypatch, kind):
    text, requests, ran = _turn(monkeypatch, kind, KINDS[kind][7])
    assert len(requests) == 1 and len(ran) == 1
    assert "MODEL ANSWER" not in text and "could not read" not in text
    assert "](#" in text


def test_without_a_step_left_the_reply_says_the_item_was_not_read(monkeypatch):
    text, requests, _ran = _turn(monkeypatch, "documents", KINDS["documents"][6], max_rounds=1)
    assert len(requests) == 1
    assert "could not read it" in text and f"[Garage notes](#document-{UID})" in text


@pytest.mark.parametrize("message", [
    "show my documents", "List all my docs please", "can you show me my notes?", "my tasks", "show my 3 latest documents",
    "which tasks are paused?", "show my active tasks", "What is in my calendar on January 14, 2027?",
    "what's on my agenda tomorrow morning?", "show my upcoming events", "what meetings do I have on Friday?",
    "what do you remember about me?", "Hey, list my skills", "list my notes, 5 titles max",
    "What are my notes?", "What's my notes?", "what are my documents?", "What are my tasks?", "what are my skills?",
    "what are my memories?", "What's my schedule this week?", "whats my agenda today", "what are my upcoming events?",
])
def test_plain_list_requests(message):
    assert preview.plain_list_request(message)


@pytest.mark.parametrize("message", [
    "What's on my calendar this week and what do I need to bring?",
    "What's on my calendar this week? Do I need to bring anything?",
    "Show my documents and tell me which one is about cars", "what's in my shopping list note?",
    "Show my tasks, which one runs first?", "which of my tasks runs most often?", "when do my tasks run?",
    "what do you remember about my sister?", "show my newest note", "list my notes that mention milk",
    "list my notes, then delete the oldest", "find my Garage notes document", "when is my next appointment?",
    "summarize my documents", "how many documents do I have?", "the second one", "", None,
    "What are my notes about?", "What are my notes about the garage?", "What are my tasks for the garage project?",
    "What's my schedule this week and what should I bring?", "What's my door code?", "What are skills?",
])
def test_anything_else_goes_back_to_the_model(message):
    assert not preview.plain_list_request(message)


@pytest.mark.parametrize("result, expected", [
    ({"error": "Provider error", "image_edit_status": 404}, "doesn't support"),
    ({"error": "Provider error", "image_edit_status": 429}, "busy"),
    ({"error": "Provider error", "image_edit_status": 502}, "HTTP 502"),
    ({"error": "Provider error", "image_edit_rejected": True}, "rejected"),
])
def test_prompt_edit_finishes_without_regeneration(monkeypatch, result, expected):
    args = {"action": "prompt", "image_id": UID, "prompt": "Make the cube blue"}
    monkeypatch.setitem(KINDS, "edit", ("image_editing", "edit_image", args, result, None, None, "", ""))
    text, requests, ran = _turn(monkeypatch, "edit", "Edit this image to make the cube blue")
    assert ran == ["prompt"]
    assert len(requests) == 1
    assert expected in text


def test_prompt_edit_success_preserves_image_id_and_allows_followup_answer(monkeypatch):
    edited_id = "22222222-2222-2222-2222-222222222222"
    args = {"action": "prompt", "image_id": UID, "prompt": "Make the cube blue"}
    result = {"image_url": "/api/generated-image/example.png", "image_id": edited_id}
    monkeypatch.setitem(KINDS, "edit", ("image_editing", "edit_image", args, result, None, None, "", ""))
    text, requests, ran, events = _turn(
        monkeypatch, "edit", "Make the cube blue and explain what colors pair well with it", return_events=True
    )
    assert ran == ["prompt"]
    assert len(requests) == 2
    assert text == "MODEL ANSWER"
    metrics = next(e for e in events if e.get("type") == "metrics")
    tool_msgs = [m for m in metrics["data"]["clean_v3_turn"] if m.get("role") == "tool"]
    assert any(edited_id in str(m.get("content") or "") for m in tool_msgs)


def test_prompt_edit_failure_in_multicall_batch_stops_before_recovery(monkeypatch):
    calls_made = []
    requests = []

    @asynccontextmanager
    async def model(client, endpoint_url, headers, request, recovery, omit_max_tokens=False):
        requests.append(request)
        delta = {"tool_calls": [
            {"index": 0, "id": "c1", "type": "function", "function": {
                "name": "ui_control", "arguments": json.dumps({"action": "open_panel", "name": "notes"})}},
            {"index": 1, "id": "c2", "type": "function", "function": {
                "name": "edit_image", "arguments": json.dumps({"action": "prompt", "image_id": UID, "prompt": "Make it blue"})}},
            {"index": 2, "id": "c3", "type": "function", "function": {
                "name": "ui_control", "arguments": json.dumps({"action": "open_panel", "name": "settings"})}},
        ]}

        class Response:
            status_code = 200
            def raise_for_status(self): pass
            async def aiter_lines(self):
                yield "data: " + json.dumps({"choices": [{"index": 0, "delta": delta}]})
                yield "data: " + json.dumps({"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]})
                yield "data: [DONE]"

        yield Response()

    async def execute(block, *args, **kwargs):
        calls_made.append(block.tool_type)
        if block.tool_type == "ui_control":
            return "ui_control", {"status": "opened", "exit_code": 0}
        return "edit_image", {"error": "Unsupported", "image_edit_status": 404, "exit_code": 1}

    monkeypatch.setattr(preview, "preview_model_response", model)
    monkeypatch.setattr(preview, "execute_tool_block", execute)
    contract = resolve_turn_contract(
        capabilities={"image_editing", "ui"}, schemas=FUNCTION_TOOL_SCHEMAS, policy=ToolPolicy())

    async def run():
        return [chunk async for chunk in preview.stream_preview(
            endpoint_url=ENDPOINT, model="Ajax",
            messages=[{"role": "user", "content": "Open notes and edit this image to make the cube blue"}],
            headers={}, turn_contract=contract,
            session_id=None, owner="tester", disabled_tools=set(), tool_policy=None, max_rounds=4,
            context_resolution=ContextResolution(
                32768, ContextEvidence.OPERATOR_DECLARED, "test", endpoint_url=ENDPOINT, model="Ajax"))]

    events = [json.loads(c[6:]) for c in asyncio.run(run()) if c.startswith("data: {")]
    assert calls_made == ["ui_control", "edit_image"]
    assert len(requests) == 1
    assert not any(e.get("type") == "tool_loop_recovery" for e in events)
    assert any("doesn't support" in (e.get("delta") or "") for e in events)
    metrics = next(e for e in events if e.get("type") == "metrics")
    turn_msgs = metrics["data"]["clean_v3_turn"]
    assistant_calls = [tc["id"] for m in turn_msgs if m.get("role") == "assistant" for tc in m.get("tool_calls") or []]
    tool_ids = [m["tool_call_id"] for m in turn_msgs if m.get("role") == "tool"]
    assert assistant_calls == ["c1", "c2"]
    assert tool_ids == ["c1", "c2"]


def test_gallery_lookup_can_still_correct_the_image_id(monkeypatch):
    args = {"action": "prompt", "image_id": "cube", "prompt": "Make the cube blue"}
    lookup = {"error": f"Image not found. Try {UID}"}
    monkeypatch.setitem(KINDS, "edit", ("image_editing", "edit_image", args, lookup, None, None, "", ""))
    text, requests, ran = _turn(monkeypatch, "edit", "Edit this image to make the cube blue")
    assert ran == ["prompt"]
    assert len(requests) == 2
    assert text == "MODEL ANSWER"
