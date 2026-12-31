"""Harness V2 regressions for explicit browser chips, Google Maps, and browser routing."""
from pathlib import Path

import pytest

import routes.chat_routes as chat_routes
from src.turn_contract import selected_tools_for_request
from tests.test_foreground_model_routing import _RouteRequest, _chat_stream_endpoint


ROOT = Path(__file__).resolve().parents[1]


async def _route_contract(monkeypatch, message, *, history=(), web=True):
    from src import tool_security

    with monkeypatch.context() as route_patch:
        endpoint = _chat_stream_endpoint(
            route_patch,
            "agent",
            {},
            session_model="odysseus-qwen3.5-tools-pre-heretic",
            session_history=history,
        )
        route_patch.setattr(
            chat_routes,
            "coerce_message_and_session",
            lambda *args, **kwargs: (message, "session-1"),
        )
        route_patch.setattr(
            tool_security,
            "owner_is_admin_or_single_user",
            lambda owner: True,
        )
        route_patch.setattr(
            "src.agent_runtime.authority.owner_is_admin_or_single_user",
            lambda owner: True,
        )
        observed = []

        async def capture_agent(*args, **kwargs):
            observed.append(kwargs["turn_contract"])
            yield 'data: {"delta":"Contract constructed."}\n\n'
            yield "data: [DONE]\n\n"

        route_patch.setattr(
            "src.agent_runtime.canonical_adapter.stream_application_turn",
            capture_agent,
        )
        request = _RouteRequest("agent")
        request._form.update({
            "message": message,
            "compare_mode": "false",
            "allow_web_search": str(web).lower(),
        })
        response = await endpoint(request)
        async for _ in response.body_iterator:
            pass
        assert len(observed) == 1
        return observed[0]


@pytest.mark.asyncio
async def test_use_browser_chip_is_an_explicit_browser_request(monkeypatch):
    chip = "Can you use the browser to verify this?"
    assert chat_routes._is_browser_verification_request(chip)
    assert chat_routes._is_explicit_browser_automation_request(chip)

    contract = await _route_contract(monkeypatch, chip, web=False)
    assert contract.permits("private_browser")


@pytest.mark.asyncio
async def test_google_maps_mention_permits_browser_without_a_navigation_verb(monkeypatch):
    prompt = "best sushi on Google Maps"
    assert chat_routes._mentions_google_maps(prompt)
    assert chat_routes._is_explicit_browser_automation_request(prompt)

    contract = await _route_contract(monkeypatch, prompt, web=False)
    assert contract.permits("private_browser")


@pytest.mark.asyncio
async def test_google_maps_url_selects_and_permits_private_browser(monkeypatch):
    prompt = "browse https://www.google.com/maps/place/Sushi+Dai and verify it"
    assert chat_routes._is_explicit_browser_automation_request(prompt)
    assert selected_tools_for_request(prompt) == frozenset({"private_browser"})

    contract = await _route_contract(monkeypatch, prompt, web=False)
    assert contract.permits("private_browser")


@pytest.mark.asyncio
async def test_summarize_action_selects_and_permits_private_browser(monkeypatch):
    prompt = (
        "Open this page in the private_browser, take a screenshot, and summarize it: "
        "https://x.com/OpenAI"
    )
    assert selected_tools_for_request(prompt) == frozenset({"private_browser"})

    contract = await _route_contract(monkeypatch, prompt, web=False)
    assert contract.permits("private_browser")


@pytest.mark.asyncio
async def test_ordinary_web_search_remains_a_web_search_turn(monkeypatch):
    prompt = "search the web for the official Python packaging guide"
    assert not chat_routes._is_explicit_browser_automation_request(prompt)
    assert selected_tools_for_request(prompt) is None

    contract = await _route_contract(monkeypatch, prompt, web=True)
    assert contract.permits("web_search")
    assert "private_browser" not in contract.required


def test_route_keeps_browser_capability_honest():
    routes = (ROOT / "routes/chat_routes.py").read_text(encoding="utf-8")
    assert "_private_browser_service_available" in routes
    assert "available=%s" in routes
