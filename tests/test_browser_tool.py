import asyncio

import pytest

from src import browser_tool


@pytest.fixture
def missing(monkeypatch, tmp_path):
    monkeypatch.setenv("ODYSSEUS_BROWSER_AUTO_INSTALL", "1")
    monkeypatch.setenv("AGENT_BROWSER_BIN", "")
    monkeypatch.setattr(browser_tool.shutil, "which", lambda name: None)
    monkeypatch.setattr(browser_tool.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(browser_tool, "running_in_container", lambda: False)
    monkeypatch.setattr(browser_tool, "_install", None)
    monkeypatch.setattr(browser_tool, "FOLDER", tmp_path)
    return tmp_path


def installer(monkeypatch, folder, code):
    script = folder / "install.py"
    script.write_text(code)
    monkeypatch.setattr(browser_tool, "INSTALLER", script)


def test_a_missing_browser_is_fetched_once(missing, monkeypatch):
    installer(monkeypatch, missing, "import sys; open(sys.argv[1] + '/runs', 'a').write('x'); print(sys.argv[1] + '/browser')")

    async def both():
        return await asyncio.gather(browser_tool.ensure(), browser_tool.ensure())

    assert asyncio.run(both()) == [f"{missing}/browser"] * 2
    assert (missing / "runs").read_text() == "x"
    assert browser_tool.find() == f"{missing}/browser"


def test_a_failed_download_says_why_and_can_be_tried_again(missing, monkeypatch):
    installer(monkeypatch, missing, "import sys; sys.exit('no internet')")
    for _ in range(2):
        with pytest.raises(RuntimeError, match="no internet"):
            asyncio.run(browser_tool.ensure())


def test_the_reason_reaches_the_browser_window(missing, monkeypatch):
    from src.live_browser import LiveBrowser
    installer(monkeypatch, missing, "import sys; sys.exit('no internet')")

    async def open_page():
        browser = LiveBrowser()
        browser._task = asyncio.create_task(browser._open_task("https://example.com"))
        await browser._task
        return await browser.status()

    state = asyncio.run(open_page())
    assert state["running"] is False and "no internet" in state["error"]


@pytest.mark.parametrize("value", ["0", "false", "FALSE", "False", "no", "NO", "off", "OFF", "", "   ", " off "])
def test_off_switch_accepts_every_documented_value(missing, monkeypatch, value):
    monkeypatch.setenv("ODYSSEUS_BROWSER_AUTO_INSTALL", value)
    assert browser_tool.installs_itself() is False
    with pytest.raises(RuntimeError, match="automatic download is off"):
        asyncio.run(browser_tool.ensure())


@pytest.mark.parametrize("value", ["1", "true", "yes"])
def test_auto_install_stays_on_for_truthy_values_outside_container(missing, monkeypatch, value):
    monkeypatch.setenv("ODYSSEUS_BROWSER_AUTO_INSTALL", value)
    assert browser_tool.installs_itself() is True


def test_find_recovers_pinned_download_after_restart_even_when_off(missing, monkeypatch):
    from scripts.install_agent_browser import VERSION, binary_name

    exe = missing / VERSION / binary_name()
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(b"#!/bin/sh\n")
    monkeypatch.setenv("ODYSSEUS_BROWSER_AUTO_INSTALL", "off")

    assert browser_tool.find() == str(exe)
    assert asyncio.run(browser_tool.ensure()) == str(exe)


def test_find_ignores_half_finished_and_unpinned_downloads(missing):
    from scripts.install_agent_browser import VERSION, binary_name

    name = binary_name()
    pinned_dir = missing / VERSION
    pinned_dir.mkdir(parents=True, exist_ok=True)

    # Other version directories do not satisfy the pinned version.
    other = missing / "0.0.1" / name
    other.parent.mkdir(parents=True, exist_ok=True)
    other.write_bytes(b"old")
    assert browser_tool.find() is None

    # A .part file alone is not complete.
    part = pinned_dir / f"{name}.part"
    part.write_bytes(b"partial")
    assert browser_tool.find() is None

    # A zero-byte binary is not usable.
    exe = pinned_dir / name
    exe.write_bytes(b"")
    assert browser_tool.find() is None

    # A non-empty binary with a lingering .part file is still treated as incomplete.
    exe.write_bytes(b"binary")
    assert browser_tool.find() is None

    # Removing the .part file completes the download.
    part.unlink()
    assert browser_tool.find() == str(exe)


def test_interrupted_chrome_install_is_retried_and_not_returned_as_found(missing, monkeypatch):
    from scripts.install_agent_browser import VERSION, binary_name

    name = binary_name()
    exe = missing / VERSION / name
    part = exe.with_name(f"{name}.part")
    # Simulate an installer run where binary extraction succeeded, .part stayed
    # until Chrome installation, and Chrome download failed.
    installer(
        monkeypatch,
        missing,
        "import pathlib, sys\n"
        f"folder = pathlib.Path(sys.argv[1]) / {VERSION!r}\n"
        "folder.mkdir(parents=True, exist_ok=True)\n"
        f"exe = folder / {name!r}\n"
        f"part = folder / {name + '.part'!r}\n"
        "runs = pathlib.Path(sys.argv[1]) / 'runs'\n"
        "count = int(runs.read_text()) + 1 if runs.exists() else 1\n"
        "runs.write_text(str(count))\n"
        "if count == 1:\n"
        "    exe.write_bytes(b'binary')\n"
        "    part.write_bytes(b'')\n"
        "    sys.exit('chrome download failed')\n"
        "part.unlink(missing_ok=True)\n"
        "print(exe)\n",
    )

    with pytest.raises(RuntimeError, match="chrome download failed"):
        asyncio.run(browser_tool.ensure())

    # After a failed Chrome download (or restart before retry), find() must return None.
    assert exe.is_file() and part.exists()
    assert browser_tool.find() is None

    # Retrying ensure() completes the install; clearing AGENT_BROWSER_BIN simulates restart.
    assert asyncio.run(browser_tool.ensure()) == str(exe)
    assert not part.exists()
    monkeypatch.setenv("AGENT_BROWSER_BIN", "")
    assert browser_tool.find() == str(exe)
