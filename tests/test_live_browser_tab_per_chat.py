"""Chats that browse at the same time do not take each other's page."""
import pytest

from src import live_browser as panel


@pytest.fixture
def browser(monkeypatch):
    live = panel.LiveBrowser()
    state = {"tabs": ["t1"], "active": "t1", "now": 1000.0}

    async def run(*args, **_kwargs):
        if args[:2] == ("tab", "list"):
            return {"data": {"tabs": [{"tabId": tab, "active": tab == state["active"]} for tab in state["tabs"]]}}
        if args[:2] == ("tab", "new"):
            state["tabs"].append(f"t{len(state['tabs']) + 1}")
            state["active"] = state["tabs"][-1]
        elif args[0] == "tab":
            state["active"] = args[1]
        return {}

    monkeypatch.setattr(live, "_run", run)
    monkeypatch.setattr(panel.time, "monotonic", lambda: state["now"])
    return live, state


async def test_two_chats_keep_their_own_page(browser):
    live, state = browser
    seen = []
    for chat, opens in (("a", True), ("b", True), ("a", False), ("b", False), ("b", False), ("a", True)):
        await live.use_tab_of_chat(chat, opens)
        seen.append(state["active"])
    assert seen == ["t1", "t2", "t1", "t2", "t2", "t1"]


async def test_a_new_chat_sees_the_page_that_is_open(browser):
    live, state = browser
    await live.use_tab_of_chat("a", True)
    await live.use_tab_of_chat("b", False)
    assert state["tabs"] == ["t1"]


async def test_a_later_chat_reuses_the_tab(browser):
    live, state = browser
    await live.use_tab_of_chat("a", True)
    state["now"] += panel._CHAT_BROWSING_FOR + 1
    await live.use_tab_of_chat("b", True)
    assert state["tabs"] == ["t1"]


async def test_a_closed_tab_is_forgotten(browser):
    live, state = browser
    await live.use_tab_of_chat("a", True)
    await live.use_tab_of_chat("b", True)
    state.update(tabs=["t2"], active="t2")
    await live.use_tab_of_chat("a", False)
    assert state["active"] == "t2" and "a" not in live._chat_tabs


async def test_the_chat_stays_in_its_tab_while_the_user_looks_at_another(browser, monkeypatch):
    live, state = browser
    live._port = 1

    async def nothing(**_kwargs):
        return {}

    monkeypatch.setattr(live, "_capture_frame", nothing)
    monkeypatch.setattr(live, "navigate", nothing)
    state["tabs"].append("t2")
    await live.use_tab_of_chat("a", True)
    await live.leave_agent_tab()
    await live.tab_action("select", "t2")
    assert (await live.tabs())["agent_tab"] == "t1"

    await live.use_tab_of_chat("a", False)
    assert state["active"] == "t1"
    await live.leave_agent_tab()
    assert state["active"] == "t2"

    live.start_turn("a")
    await live.use_tab_of_chat("a", False)
    assert state["active"] == "t2"


async def test_the_chat_goes_on_in_the_open_tab_when_its_own_is_closed(browser):
    live, state = browser
    live._chat, live._chat_used, live._agent_tab = "a", state["now"], "t9"
    await live.use_tab_of_chat("a", False)
    await live.leave_agent_tab()
    assert state["active"] == "t1" and not live._agent_tab


async def test_the_tool_runs_the_same_browser_program_as_the_panel(monkeypatch, tmp_path):
    from src import browser_tool
    from src.agent_tools.web_tools_prewave3 import PrivateBrowserTool

    for name in ("panel", "other"):
        (tmp_path / name).write_text(f"#!/bin/sh\necho ran-{name}\n")
        (tmp_path / name).chmod(0o700)
    monkeypatch.setenv("AGENT_BROWSER_SOCKET_DIR", str(tmp_path / "run"))
    monkeypatch.setattr(browser_tool, "find", lambda: str(tmp_path / "panel"))
    monkeypatch.setattr(PrivateBrowserTool, "_local_agent_browser_binary", staticmethod(lambda: str(tmp_path / "other")))
    assert panel._binary() == str(tmp_path / "panel")
    result = await PrivateBrowserTool().execute('{"action": "snapshot"}', {"session_id": "s", "owner": "alice"})
    assert "ran-panel" in str(result)
