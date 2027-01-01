"""A page's confirm() or prompt() popup must not leave the Browser panel stuck."""
import asyncio

import pytest

from src import live_browser as lb

ALREADY = '✗ A JavaScript confirm dialog is blocking the page: "{}". Resolve it with `dialog accept` or `dialog dismiss`, then retry `reload`.'
OPENED = '✗ CDP command timed out: Runtime.evaluate\n⚠ A JavaScript confirm dialog is blocking the page: "{}" — use `dialog accept` or `dialog dismiss` to resolve it'
DISMISS = ("dialog", "dismiss")


@pytest.fixture
def run(monkeypatch):
    def go(error, always=False):
        calls = []

        async def run_once(*args, **_kwargs):
            calls.append(args)
            if args != DISMISS and (always or len(calls) == 1):
                raise lb.LiveBrowserError(error[-500:])
            return {"ok": True}

        browser = lb.LiveBrowser()
        monkeypatch.setattr(browser, "_run_once", run_once)
        try:
            return asyncio.run(browser._run("reload")), calls
        except lb.LiveBrowserError:
            return None, calls
    return go


@pytest.mark.parametrize("text", ["sure?", "long " * 200])
def test_a_command_stopped_by_an_older_popup_runs_after_it_is_closed(run, text):
    assert run(ALREADY.format(text)) == ({"ok": True}, [("reload",), DISMISS, ("reload",)])


@pytest.mark.parametrize("text", ["sure?", '", then retry `reload`.'])
def test_a_command_that_opened_a_popup_is_not_repeated(run, text):
    assert run(OPENED.format(text)) == (None, [("reload",), DISMISS])


def test_a_page_that_opens_popups_again_is_retried_once(run):
    assert run(ALREADY.format("again"), always=True) == (None, [("reload",), DISMISS, ("reload",)])


def test_another_error_closes_nothing(run):
    assert run("net::ERR_FAILED") == (None, [("reload",)])
