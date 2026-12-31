"""A page's confirm() or prompt() popup must not leave the browser stuck."""
import asyncio
import json

import pytest

from src.agent_tools import web_tools_prewave3 as browser

OPENED = '✗ CDP command timed out: Runtime.evaluate\n⚠ A JavaScript prompt dialog is blocking the page: "hi" — use `dialog accept` or `dialog dismiss` to resolve it'
ALREADY = '✗ A JavaScript prompt dialog is blocking the page: "hi". Resolve it with `dialog accept` or `dialog dismiss`, then retry `evaluate`.'


@pytest.fixture
def run(monkeypatch):
    def go(first_error, closes=True, call=None):
        commands = []

        class Proc:
            pid = None

            def __init__(self, returncode):
                self.returncode = returncode

            async def communicate(self, _input=None):
                return None, None

            async def wait(self):
                return self.returncode

        async def spawn(*command, stdout=None, stderr=None, **_kwargs):
            commands.append(command)
            if command[-2:] == ("dialog", "dismiss"):
                return Proc(0 if closes else 1)
            if sum(c[-2:] != ("dialog", "dismiss") for c in commands) == 1:
                stderr.write(first_error.encode())
                return Proc(1)
            stdout.write(b'"page text"')
            return Proc(0)

        monkeypatch.setattr(browser, "_spawn_browser_cli", spawn)
        monkeypatch.setattr(browser.PrivateBrowserTool, "_local_agent_browser_binary", staticmethod(lambda: "agent-browser"))
        call = json.dumps(call or {"action": "evaluate", "script": "document.body.innerText"})
        result = asyncio.run(browser.PrivateBrowserTool().execute(call, {"session_id": "s", "subproc_env": {}}))
        return result, commands
    return go


def test_an_action_stopped_by_an_older_popup_runs_after_it_is_closed(run):
    result, commands = run(ALREADY)
    assert result["exit_code"] == 0 and "page text" in result["output"]
    assert [c[-2:] == ("dialog", "dismiss") for c in commands] == [False, True, False]


def test_an_action_that_opened_a_popup_is_not_repeated(run):
    result, commands = run(OPENED)
    assert result["exit_code"] == 1 and len(commands) == 2
    assert 'saying "hi"' in result["output"] and "dialog accept" not in result["output"]


def test_the_original_error_stays_when_the_popup_cannot_be_closed(run):
    result, commands = run(ALREADY, closes=False)
    assert result["exit_code"] == 1 and "is blocking the page" in result["output"]


def test_a_search_stopped_by_an_older_popup_is_searched_again(run):
    result, commands = run(ALREADY, call={"action": "search", "query": "cats"})
    assert "error" not in result, result
    assert commands[1][-2:] == ("dialog", "dismiss") and commands[0] == commands[2]
