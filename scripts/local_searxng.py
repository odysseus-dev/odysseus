"""Run the private search server without Docker, installing it on first use.

Started in the background by the macOS and Windows launchers; until it is up,
and if it cannot start, web search uses DuckDuckGo. Does nothing when
SEARXNG_INSTANCE is on another computer or is already running.
"""
import io
import json
import os
import platform
import secrets
import shutil
import subprocess
import sys
import urllib.request
import venv
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

COMMIT = "ef0ec03da02b62d0a977264cb90a0833dfe001ae"  # the version docker-compose.yml runs
URL = f"https://codeload.github.com/searxng/searxng/zip/{COMMIT}"


def python_in(folder):
    return folder / "venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def install(folder):
    """Return the installed copy. An install that was interrupted has no `ready` file and starts over."""
    target = folder / COMMIT[:12]
    if (target / "ready").is_file():
        return target
    shutil.rmtree(target, ignore_errors=True)
    target.mkdir(parents=True)
    with urllib.request.urlopen(URL, timeout=120) as response:
        archive = zipfile.ZipFile(io.BytesIO(response.read()))
    archive.extractall(target)
    (target / f"searxng-{COMMIT}").rename(target / "src")
    venv.create(target / "venv", with_pip=True)
    # tzdata: Windows has no time zone files of its own.
    subprocess.run([str(python_in(target)), "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
                    "--only-binary=:all:", "-r", str(target / "src" / "requirements.txt"), "tzdata"], check=True)
    if os.name == "nt":
        # SearXNG imports this Unix-only module to name a user in one error message.
        (target / "venv/Lib/site-packages/pwd.py").write_text("def getpwuid(uid):\n    raise KeyError(uid)\n", encoding="utf-8")
    (target / "ready").touch()
    return target


def settings_text(port):
    template = (ROOT / "config/searxng/settings.yml").read_text(encoding="utf-8")
    template = template.replace('"__SEARXNG_SECRET__"', json.dumps(secrets.token_urlsafe(48)))
    return template.replace("server:\n", f'server:\n  bind_address: "127.0.0.1"\n  port: {port}\n', 1)


def main(folder):
    from dotenv import load_dotenv
    from src.local_server import answers
    load_dotenv(ROOT / ".env")
    instance = os.environ.get("SEARXNG_INSTANCE") or "http://127.0.0.1:8080"
    if answers(instance):
        return 0
    copy = install(Path(folder).resolve())
    settings = copy / "settings.yml"
    settings.write_text(settings_text(urlsplit(instance).port or 80), encoding="utf-8")
    env = {**os.environ, "SEARXNG_SETTINGS_PATH": str(settings), "PYTHONPATH": str(copy / "src"), "PYTHONUTF8": "1"}
    if sys.platform == "darwin" and platform.machine() == "x86_64":
        # curl_cffi's Intel build uses CoreFoundation without loading it, so SearXNG fails to import it.
        core_foundation = "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
        existing = [entry for entry in env.get("DYLD_INSERT_LIBRARIES", "").split(":") if entry]
        if core_foundation not in existing:
            env["DYLD_INSERT_LIBRARIES"] = ":".join([*existing, core_foundation])
    command = [str(python_in(copy)), "-m", "searx.webapp"]
    if os.name == "nt":
        return subprocess.call(command, env=env)
    os.execve(command[0], command, env)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
