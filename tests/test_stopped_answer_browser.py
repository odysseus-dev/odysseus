"""Stop, reload and Resume in the real page, and what the model is sent for each request."""
import pytest

from src.stopped_answers import NOTICE, RESUME_LABEL
from tests.test_hv2_browser_integration import (
    _open_sessions, _run_is, _send, _wait_history, _wait_state, fixture_server)

SESSION = "browser-one"


def _open(context, base):
    page = context.new_page()
    page.goto(base + "/", wait_until="domcontentloaded")
    _open_sessions(page)
    page.locator(f'#session-list .session-item[data-session-id="{SESSION}"]').click()
    if page.locator("#mode-agent-btn").get_attribute("aria-pressed") != "true":
        page.locator("#mode-agent-btn").click()
    return page


def _reload(page, context, base):
    page.close()
    return _open(context, base)


def _history(context, base):
    return context.request.get(f"{base}/api/history/{SESSION}").json()["history"]


def _stop(page, base):
    page.locator("button.send-btn[data-mode=streaming]:not(.anim-launch)").click()
    _wait_state(page, base, lambda state: (state["runs"].get(SESSION) or {}).get("status") not in (None, "running"))


def _last_request(page, base, text):
    return next(r for r in reversed(_wait_state(page, base, lambda state: any(
        text in request["user"] for request in state["requests"]))["requests"]) if text in r["user"])


def test_a_stopped_answer_survives_a_reload_and_can_be_resumed(tmp_path):
    playwright = pytest.importorskip("playwright.sync_api")
    with fixture_server(tmp_path) as (base, log_path), playwright.sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        context = browser.new_context(viewport={"width": 1440, "height": 960})
        assert context.request.post(base + "/api/auth/login", data={
            "username": "alice", "password": "browser-password-1234"}).status == 200
        page = _open(context, base)
        _send(page, "Tell me about a cat.")
        _wait_history(page, "Fixture answer in browser-one", log_path)
        _wait_state(page, base, lambda state: _run_is(state, SESSION, "done", 0))

        _send(page, "Tell me a long story and hold browser one.")
        _wait_history(page, "Started one.", log_path)
        _stop(page, base)

        page = _reload(page, context, base)
        _wait_history(page, "Started one.", log_path)
        shown = page.locator("#chat-history")
        assert NOTICE not in shown.inner_text()
        assert shown.get_by_text("[Message interrupted]").count() == 1, "the finished answer was not stopped"
        first, stopped = [m for m in _history(context, base) if m["role"] == "assistant"]
        assert "stopped" not in (first.get("metadata") or {})
        assert stopped["content"] == "Started one." and stopped["metadata"]["unverified"]

        shown.locator(".resume-btn").click()
        _wait_history(page, "Continue from where you left off", log_path)
        resumed = _last_request(page, base, "Continue from where you left off")
        assert resumed["assistant"][-1].startswith(NOTICE)
        assert resumed["assistant"][-1].endswith(f"{RESUME_LABEL}\nStarted one.")
        _wait_state(page, base, lambda state: _run_is(state, SESSION, "done", 0))

        page = _reload(page, context, base)
        _wait_history(page, "Started one.", log_path)
        assert NOTICE not in page.locator("#chat-history").inner_text()
        assert RESUME_LABEL not in page.locator("#chat-history").inner_text()

        _send(page, "Tell me about a dog.")
        _wait_history(page, "Tell me about a dog.", log_path)
        later = _last_request(page, base, "Tell me about a dog.")
        assert "Started one." not in str(later) and NOTICE in str(later["assistant"])
        _wait_state(page, base, lambda state: _run_is(state, SESSION, "done", 0))

        page.locator("button.send-btn.newchat-mode:not(.anim-spin)").wait_for(timeout=15000)  # the page is idle again
        before = len(_history(context, base))
        page.locator("textarea#message").fill("Please wait without a word.")
        page.locator("textarea#message").press("Enter")
        _wait_state(page, base, lambda state: "silent" in state["started"])
        _stop(page, base)
        page.locator("#chat-history").get_by_text("Cancelled by user").first.wait_for(timeout=15000)
        page.wait_for_load_state("networkidle")
        page = _reload(page, context, base)
        _wait_history(page, "Please wait without a word.", log_path)
        history = _history(context, base)
        assert [m["role"] for m in history[before:]] == ["user", "assistant"], history[before:]
        assert "stopped" not in (history[before - 1].get("metadata") or {})
        browser.close()
