"""Rendered browser evidence against a local authenticated fixture server."""
from __future__ import annotations

import os
from pathlib import Path
import socket
import subprocess
import sys
import time

import httpx
import pytest


def _free_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def _send(page, message):
    page.locator("textarea#message").fill(message)
    assert page.locator("textarea#message").count() == 1
    page.locator("button.send-btn:visible").click()


def _open_sessions(page):
    page.wait_for_function("typeof window._odyOpenSidebar === 'function'", timeout=15000)
    if page.locator("#sidebar.hidden").count():
        page.locator("#hamburger-btn").click()
    page.locator("#sidebar:not(.hidden)").wait_for(timeout=5000)
    if page.locator("#sessions-section.collapsed").count():
        page.locator("#sessions-section .section-collapse-btn").click()
    page.locator("#session-list").wait_for(timeout=5000)


def _wait_history(page, text, log_path):
    try:
        page.locator("#chat-history").get_by_text(text, exact=False).wait_for(timeout=15000)
    except Exception as error:
        raise AssertionError((page.url, page.locator("#chat-history").inner_text()[-1200:],
                              page.request.get(page.url.split('/#')[0] + '/__hv2_fixture/state').json(),
                              log_path.read_text()[-1500:])) from error


def _open_session_menu_delete(page, session_id):
    """Hover the session row to reveal its menu button and trigger Delete across list refreshes."""
    from playwright.sync_api import Error as PlaywrightError

    deadline = time.monotonic() + 15
    row = page.locator(f'#session-list .session-item[data-session-id="{session_id}"]')
    menu_btn = row.locator(".session-menu-btn")
    danger = page.locator(".session-dropdown-menu:visible .dropdown-item-danger")
    confirm = page.get_by_role("button", name="Delete", exact=True)
    last_error = None
    while True:
        remaining_ms = int((deadline - time.monotonic()) * 1000)
        if remaining_ms <= 0:
            break
        _open_sessions(page)
        try:
            row.wait_for(state="visible", timeout=remaining_ms)
            if not danger.is_visible():
                row.hover(timeout=min(2000, remaining_ms))
                step_ms = max(250, min(2000, int((deadline - time.monotonic()) * 1000)))
                menu_btn.click(timeout=step_ms)
            step_ms = max(250, min(2000, int((deadline - time.monotonic()) * 1000)))
            danger.click(timeout=step_ms)
            return
        except PlaywrightError as error:
            if confirm.is_visible():
                return
            last_error = error
    raise AssertionError(f"Could not open delete menu for session {session_id}") from last_error


def test_authenticated_browser_streams_and_isolates_tabs(tmp_path):
    playwright = pytest.importorskip("playwright.sync_api")
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    environment = os.environ.copy()
    environment.update({
        "ODYSSEUS_DATA_DIR": str(tmp_path),
        "DATABASE_URL": "sqlite:///" + str(tmp_path / "app.db"),
        "AUTH_ENABLED": "true",
        "LOCALHOST_BYPASS": "false",
        "ODYSSEUS_CANONICAL_ENGINE_CANDIDATE": "true",
        "ODYSSEUS_STARTUP_WARMUPS": "0",
        "RESPONSE_COMPRESSION_ENABLED": "false",
    })
    log_path = Path(tmp_path) / "fixture-server.log"
    with log_path.open("w") as log:
        server = subprocess.Popen(
            [sys.executable, "-B", "-m", "uvicorn", "tests.hv2_browser_fixture_app:app",
             "--host", "127.0.0.1", "--port", str(port), "--no-access-log",
             "--timeout-keep-alive", "60"],
            env=environment, stdout=log, stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                if server.poll() is not None:
                    pytest.fail("Fixture server exited: " + log_path.read_text()[-2000:])
                try:
                    if httpx.get(base + "/login", timeout=1).status_code == 200:
                        break
                except httpx.HTTPError:
                    time.sleep(0.1)
            else:
                pytest.fail("Fixture server did not start: " + log_path.read_text()[-2000:])

            with playwright.sync_playwright() as p:
                browser = p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
                context = browser.new_context(viewport={"width": 1440, "height": 960})
                login = context.request.post(base + "/api/auth/login", data={
                    "username": "alice", "password": "browser-password-1234"})
                assert login.status == 200, login.text()
                one = context.new_page()
                one.goto(base + "/", wait_until="domcontentloaded")
                _open_sessions(one)
                one.locator('#session-list .session-item[data-session-id="browser-one"]').wait_for(timeout=15000)
                one.locator('#session-list .session-item[data-session-id="browser-one"]').click()
                if one.locator("#mode-agent-btn").get_attribute("aria-pressed") != "true":
                    one.locator("#mode-agent-btn").click()
                _send(one, "Tell me a short story about a cat.")
                _wait_history(one, "Fixture answer in browser-one", log_path)
                fixture_state = context.request.get(base + "/__hv2_fixture/state").json()
                assert ["browser-one", "main"] in fixture_state["canonical_starts"], fixture_state
                _send(one, "Tell me a short story about a dog.")
                _wait_history(one, "Fixture answer in browser-one: Tell me a short story about a dog.", log_path)
                assert "cat" in one.locator("#chat-history").inner_text()

                two = context.new_page()
                two.goto(base + "/", wait_until="domcontentloaded")
                _open_sessions(two)
                two.locator('#session-list .session-item[data-session-id="browser-two"]').wait_for(timeout=15000)
                two.locator('#session-list .session-item[data-session-id="browser-two"]').click()
                _send(one, "Tell me a long story and hold browser one.")
                _send(two, "Tell me a long story and hold browser two.")
                one.wait_for_function("""async () => {
                    const state = await (await fetch('/__hv2_fixture/state')).json();
                    return state.started.includes('one') && state.started.includes('two');
                }""", timeout=15000)
                _wait_history(one, "Processing request", log_path)
                _wait_history(two, "Processing request", log_path)
                one.locator("button.send-btn:visible").click()
                assert "Processing request" in two.locator("#chat-history").inner_text()
                release = context.request.post(base + "/__hv2_fixture/release/two")
                assert release.status == 200
                _wait_history(two, "Finished two.", log_path)
                assert "Finished two." not in one.locator("#chat-history").inner_text()
                assert "Started one." not in two.locator("#chat-history").inner_text()

                three = context.new_page()
                three.goto(base + "/", wait_until="domcontentloaded")
                _open_sessions(three)
                three.locator('#session-list .session-item[data-session-id="browser-three"]').click()
                _send(three, "Create a fixture document with the title Browser fixture document.")
                three.wait_for_function("""async () => {
                    const state = await (await fetch('/__hv2_fixture/state')).json();
                    return state.document_count === 1;
                }""", timeout=15000)
                doc_state = context.request.get(base + "/__hv2_fixture/state").json()
                assert doc_state["document_count"] == 1, doc_state
                assert doc_state["document_gate"] == [{"external_untrusted": False, "sources": []}]
                three.wait_for_function("""async () => {
                    const state = await (await fetch('/__hv2_fixture/state')).json();
                    const run = state.runs['browser-three'];
                    return run?.status === 'done' && run.subscribers === 0;
                }""", timeout=15000)
                _send(two, "Explain the fixture provider failure.")
                _wait_history(two, "Model request failed", log_path)
                assert "Model request failed" in two.locator("#chat-history").inner_text()

                _open_sessions(three)
                three.locator('#session-list .session-item[data-session-id="browser-one"]').click()
                _wait_history(three, "Fixture answer in browser-one: Tell me a short story about a dog.", log_path)
                _open_session_menu_delete(three, "browser-three")
                three.get_by_role("button", name="Delete", exact=True).click()
                three.locator('#session-list .session-item[data-session-id="browser-three"]').wait_for(
                    state="detached", timeout=15000)
                _send(three, "Tell me a long story and hold browser three.")
                three.wait_for_function("""async () => {
                    const state = await (await fetch('/__hv2_fixture/state')).json();
                    const run = state.runs['browser-one'];
                    return state.started.includes('three') && run?.subscribers === 1;
                }""", timeout=15000)
                held_run = context.request.get(base + "/__hv2_fixture/state").json()["runs"]["browser-one"]
                three.close()
                one.wait_for_function("""async runId => {
                    const state = await (await fetch('/__hv2_fixture/state')).json();
                    const run = state.runs['browser-one'];
                    return run?.id === runId && run.status === 'running' && run.subscribers === 0;
                }""", arg=held_run["id"], timeout=15000)
                resumed = context.new_page()
                resumed.goto(base + "/", wait_until="domcontentloaded")
                _open_sessions(resumed)
                with resumed.expect_response(
                    lambda response: response.url.endswith("/api/chat/resume/browser-one")
                    and response.status == 200,
                    timeout=15000,
                ) as resumption:
                    resumed.locator('#session-list .session-item[data-session-id="browser-one"]').click()
                assert resumption.value.headers["x-odysseus-run-id"] == held_run["id"]
                release_three = context.request.post(base + "/__hv2_fixture/release/three")
                assert release_three.status == 200
                _wait_history(resumed, "Finished three.", log_path)
                assert "Finished three." not in two.locator("#chat-history").inner_text()
                resumed.wait_for_function("""async runId => {
                    const state = await (await fetch('/__hv2_fixture/state')).json();
                    const run = state.runs['browser-one'];
                    return run?.id === runId && run.status === 'done' && run.subscribers === 0;
                }""", arg=held_run["id"], timeout=15000)
                browser.close()
        finally:
            server.terminate()
            try:
                server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait(timeout=10)
