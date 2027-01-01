import os
import socket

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
