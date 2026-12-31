"""Explicit browser chips and Google Maps must force real private_browser use."""
import json
import os
from pathlib import Path

import pytest

import routes.chat_routes as chat_routes
import src.agent_loop as agent_loop


ROOT = Path(__file__).resolve().parents[1]


def _forced_args(prompt, messages=None):
    block = agent_loop._forced_private_browser_block(prompt, messages or [])
    assert block is not None
    assert block.tool_type == "private_browser"
    return json.loads(block.content)


def test_use_browser_chip_is_an_explicit_browser_request():
    chip = "Can you use the browser to verify this?"
    assert chat_routes._is_browser_verification_request(chip)
    assert chat_routes._is_explicit_browser_automation_request(chip)
    assert agent_loop._is_browser_verification_request(chip)
    assert agent_loop._looks_like_explicit_browser_interaction(chip)


def test_use_browser_chip_forces_a_real_browser_open_from_recent_context():
    messages = [
        {"role": "user", "content": "What is the best sushi place in Shibuya?"},
        {"role": "assistant", "content": "Tabelog lists several options."},
    ]
    args = _forced_args("Can you use the browser to verify this?", messages)
    assert args["action"] == "open"
    assert args["url"].startswith("https://www.google.com/search?q=")
    assert "sushi" in args["url"].lower()


def test_use_browser_chip_reuses_a_recent_source_url():
    messages = [
        {"role": "assistant", "content": "Source: https://example.com/sushi-guide"},
    ]
    args = _forced_args("Can you use the browser to verify this?", messages)
    assert args == {"action": "open", "url": "https://example.com/sushi-guide"}


def test_google_maps_mention_forces_browser_without_a_navigation_verb():
    prompt = "best sushi on Google Maps"
    assert chat_routes._mentions_google_maps(prompt)
    assert chat_routes._is_explicit_browser_automation_request(prompt)
    assert agent_loop._looks_like_map_browser_request(prompt)
    args = _forced_args(prompt)
    assert args["action"] == "open"
    assert args["url"].startswith("https://www.google.com/maps/search/?api=1&query=")
    assert "sushi" in args["url"].lower()


def test_google_maps_url_is_opened_verbatim():
    prompt = "browse https://www.google.com/maps/place/Sushi+Dai and verify it"
    args = _forced_args(prompt)
    assert args == {
        "action": "open",
        "url": "https://www.google.com/maps/place/Sushi+Dai",
    }


def test_summarize_action_forces_private_browser_open_and_screenshot():
    prompt = (
        "Open this page in the private_browser, take a screenshot, and summarize it: "
        "https://x.com/OpenAI"
    )
    args = _forced_args(prompt)
    assert args == {"action": "open", "url": "https://x.com/OpenAI"}


def test_ordinary_web_search_remains_a_web_search_turn():
    prompt = "search the web for the official Python packaging guide"
    assert not chat_routes._is_explicit_browser_automation_request(prompt)
    assert not agent_loop._looks_like_explicit_browser_interaction(prompt)
    assert agent_loop._forced_private_browser_block(prompt, []) is None


def test_private_browser_prompt_describes_executable_page_actions():
    if os.getenv("ODYSSEUS_PRIVATE_BROWSER_LEGACY", "1").strip().lower() in {
        "0", "false", "no", "off",
    }:
        pytest.skip("legacy private_browser execution is disabled")
    section = agent_loop.TOOL_SECTIONS["private_browser"].lower()
    assert "metadata only" not in section
    assert "agent-browser" in section
    assert "google maps" in section
    assert '"action": "open"' in section


def test_metadata_only_refusal_is_detected_as_false_unavailable():
    claim = (
        "I can't use the browser here; the browser integration only exposes "
        "session metadata."
    )
    assert agent_loop._false_unavailable_tool_claim(
        claim, {"private_browser"}
    ) == "private_browser"


def test_clean_loop_and_route_keep_browser_capability_honest():
    clean = (ROOT / "src/clean_agent_preview.py").read_text(encoding="utf-8")
    routes = (ROOT / "routes/chat_routes.py").read_text(encoding="utf-8")
    loop = (ROOT / "src/agent_loop.py").read_text(encoding="utf-8")
    assert "ODYSSEUS_PRIVATE_BROWSER_LEGACY" in clean
    assert "_private_browser_service_available" in routes
    assert "available=%s" in routes
    assert "normalized explicit browser request to deterministic" in loop
    assert "it is installed and executes real page" in loop
