"""The first thing a person does in a new chat, in the real page."""
from contextlib import contextmanager

import pytest

from tests.test_hv2_browser_integration import fixture_server

TEXT = "Help me plan a trip to Lisbon in spring."
NO_MODEL = {"json": {"endpoint_id": "", "endpoint_url": "", "model": ""}}


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    with fixture_server(tmp_path_factory.mktemp("first-message")) as (base, _):
        yield base


@contextmanager
def new_chat(base, answer_default_chat):
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        assert context.request.post(base + "/api/auth/login", data={
            "username": "alice", "password": "browser-password-1234"}).status == 200
        page = context.new_page()
        page.route("**/api/models*", lambda route: route.fulfill(json={"hosts": [], "items": []}))
        page.goto(base + "/", wait_until="domcontentloaded")
        # Appears last, when the page has loaded the account, the chats and the models.
        page.locator("#welcome-start").wait_for(timeout=60000)
        page.route("**/api/default-chat", answer_default_chat)
        yield page
        browser.close()


def focused(page):
    return page.evaluate("document.activeElement.id")


@pytest.mark.parametrize("default_chat, can_add, notice", [
    (NO_MODEL, True, "No model can answer yet. Your message is still here."),
    (NO_MODEL, False, "Ask an administrator to add a model."),
    ({"status": 503, "json": {"detail": "Unavailable"}}, True, "The chat could not be started."),
], ids=["admin", "no rights", "server error"])
def test_the_text_stays_and_the_page_says_what_to_do(server, default_chat, can_add, notice):
    with new_chat(server, lambda route: route.fulfill(**default_chat)) as page:
        page.evaluate("can => { window._canManageSettings = can; }", can_add)
        page.locator("#message").fill(TEXT)
        page.keyboard.press("Enter")
        toast = page.locator("#toast.show")
        toast.get_by_text(notice).wait_for()

        assert page.locator("#message").input_value() == TEXT
        assert focused(page) == "message"
        assert page.locator("#chat-history .msg").count() == 0
        assert page.locator("#welcome-screen").is_visible()
        add_model = toast.get_by_role("button", name="Add a model")
        if default_chat is NO_MODEL and can_add:
            add_model.click()
            page.locator("#adm-epLocalUrl").wait_for()
        else:
            assert add_model.count() == 0


def look_at_settings(page):
    page.evaluate("window.settingsModule.open('services')")
    page.locator("#adm-epLocalUrl").wait_for()
    page.evaluate("document.activeElement.blur()")


@pytest.mark.parametrize("move_on", [
    lambda page: page.locator(".sidebar button:visible").first.focus(), look_at_settings,
], ids=["another control", "settings"])
def test_a_late_notice_does_not_take_the_cursor_back(server, move_on):
    waiting = []
    with new_chat(server, lambda route: waiting.append(route)) as page:
        page.locator("#message").fill(TEXT)
        with page.expect_request("**/api/default-chat"):
            page.keyboard.press("Enter")
        # The mode of this message is already settled.
        assert page.locator("#incognito-btn").is_disabled()
        move_on(page)
        for route in waiting:
            route.fulfill(**NO_MODEL)
        page.locator("#toast.show").get_by_text("No model can answer yet.").wait_for()

        assert focused(page) != "message"
        assert page.locator("#incognito-btn").is_enabled()


def test_a_command_takes_the_place_of_the_welcome_screen(server):
    with new_chat(server, lambda route: route.fulfill(**NO_MODEL)) as page:
        page.locator("#message").fill("/todo Buy tea")
        page.keyboard.press("Enter")
        page.locator("#chat-history .msg").first.wait_for()

        assert not page.locator("#welcome-screen").is_visible()
