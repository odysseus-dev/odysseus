import os
import socket
import subprocess
import sys
import threading
from unittest.mock import AsyncMock, Mock

import pytest

from src import live_browser

NAMES = ("SingletonLock", "SingletonSocket", "SingletonCookie")

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Chromium uses these links on POSIX only")


@pytest.fixture
def profile(tmp_path, monkeypatch):
    monkeypatch.setattr(live_browser, "PROFILE_DIR", tmp_path)
    (tmp_path / "Cookies").write_text("kept")

    def lock(host, pid=479):
        (tmp_path / "SingletonLock").symlink_to(f"{host}-{pid}")
        (tmp_path / "SingletonSocket").symlink_to("/nonexistent/SingletonSocket")
        (tmp_path / "SingletonCookie").symlink_to("123")

    return tmp_path, lock


def _left(path):
    return [name for name in NAMES if (path / name).is_symlink()]


def test_updated_container_releases_the_previous_containers_lock(profile, monkeypatch):
    path, lock = profile
    lock("old-container", os.getpid())
    monkeypatch.setattr(live_browser, "running_in_container", lambda: True)
    live_browser._release_stale_profile_lock()
    assert _left(path) == []
    assert (path / "Cookies").read_text() == "kept"


@pytest.mark.parametrize("alive", [True, False])
def test_renamed_computer_releases_only_a_dead_browsers_lock(profile, monkeypatch, alive):
    path, lock = profile
    lock("old-name")
    monkeypatch.setattr(live_browser, "running_in_container", lambda: False)
    monkeypatch.setattr(live_browser, "_process_alive", lambda pid: alive)
    live_browser._release_stale_profile_lock()
    assert bool(_left(path)) is alive


def test_lock_of_this_computer_and_missing_lock_are_left_alone(profile, monkeypatch):
    path, lock = profile
    monkeypatch.setattr(live_browser, "running_in_container", lambda: True)
    live_browser._release_stale_profile_lock()
    lock(socket.gethostname())
    live_browser._release_stale_profile_lock()
    assert _left(path) == list(NAMES)


@pytest.mark.skipif(os.name == "nt", reason="Chrome locks a profile with links on macOS and Linux only.")
@pytest.mark.parametrize("ours", [True, False])
def test_a_forgotten_browser_is_stopped_but_no_other_process(profile, ours):
    path, lock = profile
    folder = path if ours else path / "another"
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", f"--user-data-dir={folder}"])
    threading.Thread(target=process.wait, daemon=True).start()  # so that it does not stay as a zombie
    try:
        lock(socket.gethostname(), process.pid)
        assert live_browser._stop_forgotten_browser() is ours
        assert live_browser._process_alive(process.pid) is not ours
    finally:
        process.kill()


@pytest.mark.parametrize("error", [
    FileNotFoundError(),
    PermissionError(),
    subprocess.TimeoutExpired("ps", 5),
    subprocess.CalledProcessError(1, "ps"),
    UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid"),
])
async def test_locked_profile_when_process_cannot_be_checked(profile, monkeypatch, error):
    path, lock = profile
    lock(socket.gethostname())
    browser = live_browser.LiveBrowser()
    open_page = AsyncMock(side_effect=live_browser.LiveBrowserError("ProcessSingleton"))
    monkeypatch.setattr(browser, "_run", open_page)
    run = Mock(side_effect=error)
    monkeypatch.setattr(subprocess, "run", run)
    kill = Mock()
    monkeypatch.setattr(os, "kill", kill)

    with pytest.raises(live_browser.LiveBrowserError, match="restart Odysseus"):
        await browser._launch("about:blank")

    run.assert_called_once()
    assert run.call_args.kwargs.get("check") is True
    assert run.call_args.kwargs.get("errors") == "replace"
    open_page.assert_awaited_once()
    kill.assert_not_called()
    assert _left(path) == list(NAMES)


@pytest.mark.parametrize("stopped", [True, False])
async def test_a_locked_profile_is_freed_and_opened_once_more(monkeypatch, stopped):
    browser, calls = live_browser.LiveBrowser(), []

    async def run(*args, **_kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise live_browser.LiveBrowserError("Failed to create a ProcessSingleton for your profile directory. Broken pipe (32)")

    monkeypatch.setattr(browser, "_run", run)
    monkeypatch.setattr(live_browser, "_stop_forgotten_browser", lambda: stopped)
    if stopped:
        await browser._launch("https://example.com")
    else:
        with pytest.raises(live_browser.LiveBrowserError, match="restart Odysseus"):
            await browser._launch("https://example.com")
    assert len(calls) == (2 if stopped else 1)
