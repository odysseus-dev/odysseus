"""A message typed in the browser window gets the browser and nothing else."""
from types import SimpleNamespace

import pytest

from src.agent_tools.web_tools_prewave3 import PrivateBrowserTool
from src.tool_security import browser_window_disabled_tools


def test_every_other_tool_is_off():
    off = browser_window_disabled_tools()
    assert {"bash", "python", "web_search", "manage_notes", "send_email", "read_file"} <= off
    assert "private_browser" not in off


async def test_the_router_has_nothing_to_pick(monkeypatch):
    from src import ajax_loop

    contract = SimpleNamespace(offered=frozenset({"private_browser"}), routing_experiment="")
    monkeypatch.setattr(ajax_loop, "_configured_model_tool_surface_raw",
                        lambda *_a, **_k: pytest.fail("the router ran"))
    assert await ajax_loop._spec_router_contract_async(contract, [], set(), "", "m", "o", {}) is contract


@pytest.mark.parametrize("args, expected", [
    ({"target": "Sign in"}, ["find", "text", "Sign in", "click"]),
    ({"text": "More information"}, ["find", "text", "More information", "click"]),
    ({"target": "@e2"}, ["click", "@e2"]),
    ({"target": "#submit"}, ["click", "#submit"]),
    ({"target": "button"}, ["click", "button"]),
    ({"target": "div.card a"}, ["click", "div.card a"]),
])
def test_a_click_takes_the_words_on_the_page(args, expected):
    command, _, error = PrivateBrowserTool()._command_for_action([], "click", args)
    assert error is None and command == expected
