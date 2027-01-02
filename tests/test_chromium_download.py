"""Odysseus downloads ungoogled-chromium for web pages, and keeps a browser the user chose."""
import asyncio
import hashlib
import io
import tarfile
import zipfile

import pytest

from scripts import install_agent_browser as installer
from src import browser_tool, live_browser


def archive(name, program):
    data = io.BytesIO()
    if name.endswith(".zip"):
        with zipfile.ZipFile(data, "w") as out:
            out.writestr(program, b"browser")
    else:
        with tarfile.open(fileobj=data, mode="w:xz") as out:
            info = tarfile.TarInfo(program)
            info.size, info.mode = 7, 0o755
            out.addfile(info, io.BytesIO(b"browser"))
    return data.getvalue()


@pytest.fixture
def computer(monkeypatch, tmp_path):
    monkeypatch.delenv("AGENT_BROWSER_EXECUTABLE_PATH", raising=False)
    monkeypatch.delenv("AGENT_BROWSER_BIN", raising=False)
    monkeypatch.setattr(installer.Path, "home", lambda: tmp_path / "home")
    monkeypatch.setattr(browser_tool, "FOLDER", tmp_path / "tools")
    monkeypatch.setattr(browser_tool, "_installer", installer)
    monkeypatch.setattr(browser_tool.shutil, "which", lambda name: None)
    monkeypatch.setattr(browser_tool, "_install", None)
    monkeypatch.setattr(installer, "_starts", lambda program: True)
    asked = []

    def use(system, machine="x86_64", broken=False):
        monkeypatch.setattr(installer.platform, "system", lambda: system)
        monkeypatch.setattr(installer.platform, "machine", lambda: machine)
        repository, tag, name, _ = installer._chromium_file()
        home = tmp_path / "tools" / f"chromium-{installer.CHROMIUM_VERSION}"
        package = archive(name, installer.chromium_path(tmp_path / "tools").relative_to(home).as_posix())
        key = next(key for key, value in installer.CHROMIUM_FILES.items() if value[2] == name)
        digest = "0" * 64 if broken else hashlib.sha256(package).hexdigest()
        monkeypatch.setitem(installer.CHROMIUM_FILES, key, (repository, tag, name, digest))

        def urlopen(url, timeout):
            asked.append(url)
            return io.BytesIO(package)
        monkeypatch.setattr(installer.urllib.request, "urlopen", urlopen)
        tool = tmp_path / "tools" / installer.VERSION / installer.binary_name()
        tool.parent.mkdir(parents=True, exist_ok=True)
        tool.write_bytes(b"tool")
        return tool
    use.asked = asked
    return use


@pytest.mark.parametrize("system,machine", [("Linux", "x86_64"), ("Linux", "aarch64"), ("Windows", "AMD64"), ("Windows", "ARM64")])
def test_it_is_downloaded_once_and_used(computer, tmp_path, system, machine):
    tool = computer(system, machine)
    assert installer.install(tmp_path / "tools") == tool
    installer.install(tmp_path / "tools")
    assert len(computer.asked) == 1
    program = installer.chromium_path(tmp_path / "tools")
    assert program.read_bytes() == b"browser"
    assert browser_tool.find() == str(tool)
    env = live_browser.LiveBrowser().command_env()
    assert env["AGENT_BROWSER_EXECUTABLE_PATH"] == str(program)
    assert f"Chrome/{installer.CHROMIUM_VERSION.split('.')[0]}.0.0.0" in env["AGENT_BROWSER_USER_AGENT"]


@pytest.mark.parametrize("machine", ["arm64", "x86_64"])
def test_the_mac_has_it_too(machine, tmp_path):
    assert installer._chromium_file("Darwin", machine)[2].endswith(".dmg")
    assert installer.chromium_path(tmp_path, "Darwin", machine).parts[-4:] == ("Chromium.app", "Contents", "MacOS", "Chromium")


def test_a_changed_download_is_refused_and_leaves_nothing(computer, tmp_path):
    computer("Linux", broken=True)
    with pytest.raises(RuntimeError, match="checksum"):
        installer.install(tmp_path / "tools")
    assert not installer.chromium_path(tmp_path / "tools").exists()
    assert not list((tmp_path / "tools").glob("download-*"))


def test_the_chrome_from_before_stays_in_use_when_it_cannot_be_downloaded(computer, tmp_path):
    tool = computer("Linux", broken=True)
    (tmp_path / "home" / ".agent-browser" / "browsers" / "chrome-1").mkdir(parents=True)
    assert installer.install(tmp_path / "tools") == tool
    assert browser_tool.find() == str(tool) and browser_tool.chromium(str(tool)) is None


def test_a_new_version_replaces_the_old_one(computer, tmp_path):
    computer("Linux")
    old = tmp_path / "tools" / "chromium-0.1"
    old.mkdir(parents=True)
    installer.install(tmp_path / "tools")
    assert not old.exists() and installer.chromium_path(tmp_path / "tools").is_file()


def test_a_browser_the_user_chose_is_kept(computer, tmp_path, monkeypatch):
    tool = computer("Linux")
    monkeypatch.setenv("AGENT_BROWSER_EXECUTABLE_PATH", "/usr/bin/brave")
    installer.install(tmp_path / "tools")
    assert not computer.asked
    assert browser_tool.chromium(str(tool)) is None
    assert live_browser.LiveBrowser().command_env()["AGENT_BROWSER_EXECUTABLE_PATH"] == "/usr/bin/brave"


@pytest.mark.parametrize("own_browser,fetches", [(None, 1), ("/usr/bin/brave", 0)])
def test_an_install_from_before_gets_it_at_the_next_start(computer, monkeypatch, own_browser, fetches):
    tool = computer("Linux")
    monkeypatch.setattr(browser_tool, "installs_itself", lambda: True)
    if own_browser:
        monkeypatch.setenv("AGENT_BROWSER_EXECUTABLE_PATH", own_browser)
    done = []

    async def fetch():
        done.append(1)
        return str(tool)
    monkeypatch.setattr(browser_tool, "_fetch", fetch)
    asyncio.run(browser_tool.ensure_at_startup())
    assert len(done) == fetches


def test_a_computer_that_refuses_it_gets_chrome_and_no_second_download(computer, tmp_path, monkeypatch):
    tool = computer("Windows", "AMD64")
    monkeypatch.setattr(installer, "_starts", lambda program: False)
    ran = []
    monkeypatch.setattr(installer.subprocess, "run", lambda command, **_: ran.append(command))
    for _ in range(2):
        assert installer.install(tmp_path / "tools") == tool
        (tmp_path / "home" / ".agent-browser" / "browsers" / "chrome-1").mkdir(parents=True, exist_ok=True)
    assert ran == [[str(tool), "install"]] and len(computer.asked) == 1
    assert browser_tool.find() == str(tool) and browser_tool.chromium(str(tool)) is None
    assert not browser_tool._misses_chromium(str(tool))


def test_a_program_that_cannot_run_does_not_start(tmp_path):
    broken = tmp_path / "chrome"
    broken.write_bytes(b"not a program")
    assert installer._starts(broken) is False
