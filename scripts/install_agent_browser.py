"""Install the program Odysseus drives web pages with, and a browser for it.

The browser is ungoogled-chromium, which contacts nobody by itself. Set
AGENT_BROWSER_EXECUTABLE_PATH to use another one. The Docker image has both. The macOS and Windows launchers run this instead and
start the app with the printed path in AGENT_BROWSER_BIN.
"""
import base64
import hashlib
import io
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

VERSION = "0.35.0"  # keep in step with the Dockerfile
URL = f"https://registry.npmjs.org/agent-browser/-/agent-browser-{VERSION}.tgz"
SHA512 = "F09TmwbZPNR4PldK3hROrX6b6Q4KfvjDi1OTWlLSCQbbm2ujQcmuOzn/NXk/ilzM4INR+eeaEYpm6y3f/28j+w=="

CHROMIUM_VERSION = "159.0.8154.112"  # a new version reaches everyone at their next start
CHROMIUM_FILES = {
    "linux-x64": ("portablelinux", "159.0.8154.112-1", "ungoogled-chromium-159.0.8154.112-1-x86_64_linux.tar.xz",
        "d80a20197637712e6d93d28803e7dc24fff72e567571284d6c6c5a5f3bceff1c"),
    "linux-arm64": ("portablelinux", "159.0.8154.112-1", "ungoogled-chromium-159.0.8154.112-1-arm64_linux.tar.xz",
        "e9f0e5a44392b911ab0a09c5d495cc36f937665fc0351cfdb438ed379b609b6c"),
    "darwin-x64": ("macos", "159.0.8154.112-1.1", "ungoogled-chromium_159.0.8154.112-1.1_x86_64-macos.dmg",
        "20404585203e09d88fe4244db1ce05dfbfce523b6adfae7454ad0e83b55302e8"),
    "darwin-arm64": ("macos", "159.0.8154.112-1.1", "ungoogled-chromium_159.0.8154.112-1.1_arm64-macos.dmg",
        "fa9340288e7609d1d345ac5a35482aef088353e3fd5845c9fc708f92ffda7ee8"),
    "windows-x64": ("windows", "159.0.8154.112-1.1", "ungoogled-chromium_159.0.8154.112-1.1_windows_x64.zip",
        "0605aabc71e05a580023bc660d07ba2bbc704c2605f641d955e35d01d27d311f"),
    "windows-arm64": ("windows", "159.0.8154.112-1.1", "ungoogled-chromium_159.0.8154.112-1.1_windows_arm64.zip",
        "3feb8deafc9f39e442298d6bb44dc318afeade3728bd724b06ac7725613b0799"),
}


def binary_name(system=None, machine=None):
    system = (system or platform.system()).lower()
    arm = (machine or platform.machine()).lower() in {"arm64", "aarch64"}
    if system == "windows":
        return "agent-browser-win32-x64.exe"  # Windows on Arm runs x64 programs
    return f"agent-browser-{system}-{'arm64' if arm else 'x64'}"


def _chromium_file(system=None, machine=None):
    system = (system or platform.system()).lower()
    arm = (machine or platform.machine()).lower() in {"arm64", "aarch64"}
    return CHROMIUM_FILES.get(f"{system}-{'arm64' if arm else 'x64'}")


def chromium_path(folder, system=None, machine=None):
    """Where the program of ungoogled-chromium is, or will be. None when there is no build for this computer."""
    known = _chromium_file(system, machine)
    if known is None:
        return None
    home = Path(folder) / f"chromium-{CHROMIUM_VERSION}"
    if known[0] == "macos":
        return home / "Chromium.app" / "Contents" / "MacOS" / "Chromium"
    return home / known[2].removesuffix(".tar.xz").removesuffix(".zip") / ("chrome.exe" if known[0] == "windows" else "chrome")


def _unpack(package, folder):
    if package.suffix == ".dmg":
        disk = folder.parent / "disk"
        disk.mkdir()
        subprocess.run(["hdiutil", "attach", "-quiet", "-nobrowse", "-readonly", "-mountpoint", str(disk), str(package)],
                       check=True, stdout=sys.stderr, timeout=300)
        try:
            # Keeps the links inside the app, which its signature covers.
            shutil.copytree(disk / "Chromium.app", folder / "Chromium.app", symlinks=True)
        finally:
            subprocess.run(["hdiutil", "detach", "-quiet", "-force", str(disk)], stdout=sys.stderr, timeout=60)
    elif package.suffix == ".zip":
        with zipfile.ZipFile(package) as archive:
            archive.extractall(folder)
    else:
        with tarfile.open(package) as archive:
            archive.extractall(folder, filter="data")


def refused(folder):
    """Exists when this computer did not let this version start, so it is not downloaded again."""
    return Path(folder) / f"chromium-{CHROMIUM_VERSION}.refused"


def _starts(program):
    """Windows may block a program without a publisher's signature."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile:
        command = [str(program), "--headless=new", "--no-first-run", "--disable-gpu", "--use-mock-keychain",
                   f"--user-data-dir={profile}", "--dump-dom", "data:text/html,<p>works"]
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            command.append("--no-sandbox")
        try:
            result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            return False
        return b"works" in result.stdout


def install_chromium(folder):
    """Download ungoogled-chromium when this version is missing, and drop older ones."""
    program = chromium_path(folder)
    if program.is_file():
        return program
    repository, tag, name, sha256 = _chromium_file()
    Path(folder).mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder, prefix="download-") as work:
        package = Path(work) / name
        digest = hashlib.sha256()
        url = f"https://github.com/ungoogled-software/ungoogled-chromium-{repository}/releases/download/{tag}/{name}"
        with urllib.request.urlopen(url, timeout=60) as response, package.open("wb") as out:
            while block := response.read(1 << 20):
                digest.update(block)
                out.write(block)
        if digest.hexdigest() != sha256:
            raise RuntimeError("the download does not match its checksum")
        unpacked = Path(work) / "unpacked"
        unpacked.mkdir()
        _unpack(package, unpacked)
        home = Path(folder) / f"chromium-{CHROMIUM_VERSION}"
        if not (unpacked / program.relative_to(home)).is_file():
            raise RuntimeError("the download does not hold the browser")
        if not _starts(unpacked / program.relative_to(home)):
            refused(folder).touch()
            raise RuntimeError("this computer does not let it start")
        shutil.rmtree(home, ignore_errors=True)
        unpacked.replace(home)
    for old in Path(folder).glob("chromium-*"):
        if old != home:
            shutil.rmtree(old, ignore_errors=True)
    return program


def _has_chrome():
    browsers = Path.home() / ".agent-browser" / "browsers"
    return browsers.is_dir() and any(browsers.iterdir())


def _install_browser(tool, folder, part):
    if os.environ.get("AGENT_BROWSER_EXECUTABLE_PATH"):
        return
    if chromium_path(folder) is not None and not refused(folder).exists():
        try:
            install_chromium(folder)
            return
        except Exception as error:
            if not refused(folder).exists() and (part.exists() or not _has_chrome()):
                raise
            print(f"Could not install ungoogled-chromium, using Chrome instead: {error}", file=sys.stderr)
    if part.exists() or not _has_chrome():
        part.write_bytes(b"")
        subprocess.run([str(tool), "install"], check=True, stdout=sys.stderr, timeout=900)


def install(folder):
    target = Path(folder) / VERSION / binary_name()
    part = target.with_name(target.name + ".part")
    if not target.is_file() or target.stat().st_size == 0:
        with urllib.request.urlopen(URL, timeout=60) as response:
            package = response.read()
        if base64.b64encode(hashlib.sha512(package).digest()).decode() != SHA512:
            raise RuntimeError("the download does not match its checksum")
        with tarfile.open(fileobj=io.BytesIO(package)) as archive:
            program = archive.extractfile(f"package/bin/{target.name}").read()
        target.parent.mkdir(parents=True, exist_ok=True)
        # Keep the .part marker until the browser's installation also succeeds so a
        # restart or retry does not treat a half-finished install as complete.
        part.write_bytes(b"")
        staged = target.with_name(target.name + ".tmp")
        staged.write_bytes(program)
        staged.chmod(0o755)
        staged.replace(target)
    _install_browser(target, folder, part)
    part.unlink(missing_ok=True)
    return target


if __name__ == "__main__":
    try:
        print(install(sys.argv[1]))
    except Exception as error:
        sys.exit(f"Could not install the web browser tool: {error}")
