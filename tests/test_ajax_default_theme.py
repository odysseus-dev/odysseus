"""Ajax restores the default theme, and reading the theme never ends a request to change it."""
import asyncio
import json
from contextlib import asynccontextmanager

import pytest

from routes import prefs_routes
from src import clean_agent_preview as preview
from src.agent_runtime.context_resolution import ContextEvidence, ContextResolution
from src.ai_interaction import do_ui_control
from src.tool_policy import ToolPolicy
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
from src.turn_contract import resolve_turn_contract

ENDPOINT = "http://model.invalid/v1/chat/completions"


@pytest.mark.parametrize("text", [
    "Go back to the default theme", "go back to default theme please", "Can you switch to the default theme?",
    "ok, restore the original theme", "Use the default theme again", "Reset the theme", "reset my theme to default",
    "Change the theme back to the default.",
])
def test_recognizes_a_request_for_the_default_theme(text):
    assert preview.default_theme_request_args(text) == {"action": "set_theme", "name": "default"}


@pytest.mark.parametrize("text", [
    "What is the default theme?", "Go back to the ocean theme", "Go back to the default model", "Reset it",
    "Go back to the default theme and open my notes", "Make a theme like the default theme", "", None,
])
def test_leaves_other_requests_to_the_model(text):
    assert preview.default_theme_request_args(text) is None


def _turn(monkeypatch, message, calls, *, model_name="Ajax"):
    """Run the real engine loop and the real theme tool with a scripted model."""
    prefs, requests = {"theme": {"name": "ocean"}}, []
    monkeypatch.setattr(prefs_routes, "_load_for_user", lambda owner: dict(prefs))
    monkeypatch.setattr(prefs_routes, "_save_for_user", lambda owner, saved: prefs.update(saved))

    @asynccontextmanager
    async def model(client, endpoint_url, headers, request, recovery, omit_max_tokens=False):
        step = len(requests)
        requests.append(request)
        if step < len(calls):
            delta = {"tool_calls": [{"index": 0, "id": f"call{step}", "type": "function", "function": {
                "name": "ui_control", "arguments": json.dumps(calls[step])}}]}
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
        return "ui_control", {**await do_ui_control(block.content, owner="tester"), "exit_code": 0}

    monkeypatch.setattr(preview, "preview_model_response", model)
    monkeypatch.setattr(preview, "execute_tool_block", execute)
    contract = resolve_turn_contract(
        capabilities={"ui"}, schemas=FUNCTION_TOOL_SCHEMAS, policy=ToolPolicy())

    async def run():
        return [chunk async for chunk in preview.stream_preview(
            endpoint_url=ENDPOINT, model=model_name,
            messages=[{"role": "user", "content": message}], headers={}, turn_contract=contract,
            session_id=None, owner="tester", disabled_tools=set(), tool_policy=None, max_rounds=6,
            context_resolution=ContextResolution(
                32768, ContextEvidence.OPERATOR_DECLARED, "test", endpoint_url=ENDPOINT, model=model_name))]

    output = "".join(asyncio.run(run()))
    return prefs["theme"]["name"], output, requests


def test_the_default_theme_is_applied_without_asking_the_model(monkeypatch):
    theme, output, requests = _turn(monkeypatch, "Go back to the default theme", [{"action": "get_theme"}])
    assert theme == "dark"
    assert "Dark theme is active." in output
    assert requests == []


@pytest.mark.parametrize("model_name, message", [
    ("Ajax", "I don't like this, put the normal theme back"),
    ("other-model", "I don't like this, put the normal theme back"),
    ("Ajax", "Can I have the default theme back?"),
    ("Ajax", "default theme please"),
    ("Ajax", "Change my current theme to the normal one"),
    ("Ajax", "Remets le thème par défaut"),
])
def test_reading_the_theme_first_does_not_end_a_change(monkeypatch, model_name, message):
    theme, output, requests = _turn(monkeypatch, message, [
        {"action": "get_theme"}, {"action": "set_theme", "name": "dark"}], model_name=model_name)
    assert theme == "dark"
    assert len(requests) == 2
    # The model reads which theme is the default instead of guessing it.
    assert "The default theme is dark." in json.dumps(requests[1]["messages"])


def test_a_question_about_the_theme_still_ends_with_the_answer(monkeypatch):
    theme, output, requests = _turn(monkeypatch, "Which theme is active?", [{"action": "get_theme"}])
    assert theme == "ocean"
    assert "Current theme: ocean." in output
    assert len(requests) == 1


@pytest.mark.parametrize("message", [
    "What is the default theme?",
    "Which theme is the default?",
    "What themes are available?",
    "What theme is active? Turn it to light.",
    "What theme is active? Replace it with light.",
    "What theme is active? Also open my notes.",
    "What is the current theme and its colors?",
])
def test_default_available_and_mixed_theme_questions_do_not_short_circuit_to_current_theme(message):
    result = {"results": "Current theme: ocean. The default theme is dark.", "current_theme": "ocean", "theme_known": True}
    assert preview.ui_panel_terminal_response(result, args={"action": "get_theme"}, user_text=message) == ""


def test_get_theme_terminal_response_handles_multimodal_user_text():
    result = {"results": "Current theme: ocean. The default theme is dark.", "current_theme": "ocean", "theme_known": True}
    multimodal = [{"type": "text", "text": "Which theme is active?"}]
    assert preview.ui_panel_terminal_response(result, args={"action": "get_theme"}, user_text=multimodal) == "Current theme: ocean."
