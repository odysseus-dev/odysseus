"""Start a packaged Odysseus app and check that it serves its first pages.

Usage: python smoke_desktop_app.py [--timeout SECONDS] -- <app> [args...]

The app runs with a throwaway data directory and a free loopback port.
"""
import argparse
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

HEALTH_PATH = "/api/health"
REQUIRED_PATHS = ("/login", "/static/manifest.json")
LOG_TAIL_LINES = 80

_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class SmokeFailure(Exception):
    pass


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _get(port: int, path: str) -> bytes:
    with _opener.open(f"http://127.0.0.1:{port}{path}", timeout=10) as response:
        return response.read()


def _is_healthy(port: int) -> bool:
    try:
        return json.loads(_get(port, HEALTH_PATH)).get("status") == "healthy"
    except (OSError, ValueError):
        return False


def _stop(process: subprocess.Popen) -> None:
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            capture_output=True, check=False,
        )
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    process.wait(timeout=30)


def run(command: list[str], data_dir: Path, *, port: int | None = None, timeout: float = 180) -> None:
    port = port or free_port()
    env = {
        **os.environ,
        "APP_BIND": "127.0.0.1",
        "APP_PORT": str(port),
        "ODYSSEUS_DATA_DIR": str(data_dir),
        # In the packaged app each built-in MCP server would start a second
        # copy of the app until issue 6153 is fixed.
        "ODYSSEUS_DISABLE_MCP": "1",
        # The download runs detached and would outlive this check.
        "ODYSSEUS_BROWSER_AUTO_INSTALL": "0",
    }
    # Output is not redirected: a windowed build must cope with having no streams.
    process = subprocess.Popen(command, env=env, start_new_session=os.name != "nt")
    try:
        started = time.monotonic()
        while not _is_healthy(port):
            if process.poll() is not None:
                raise SmokeFailure(f"The app exited with code {process.returncode} during startup.")
            if time.monotonic() - started > timeout:
                raise SmokeFailure(f"The app did not become healthy within {timeout:g} seconds.")
            time.sleep(0.5)
        print(f"{HEALTH_PATH} is healthy after {time.monotonic() - started:.1f} seconds")
        for path in REQUIRED_PATHS:
            try:
                body = _get(port, path)
            except urllib.error.HTTPError as error:
                raise SmokeFailure(f"{path} returned HTTP {error.code}.") from error
            except OSError as error:
                raise SmokeFailure(f"{path} could not be loaded: {error}") from error
            print(f"{path} returned {len(body)} bytes")
    finally:
        _stop(process)


def _log_tail(data_dir: Path) -> str:
    log = data_dir / "logs" / "app.log"
    if not log.is_file():
        return "The app wrote no log file."
    return "\n".join(log.read_text(encoding="utf-8", errors="replace").splitlines()[-LOG_TAIL_LINES:])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--timeout", type=float, default=180)
    parser.add_argument("command", nargs="+")
    args = parser.parse_args()
    # Windows can hold the log and database open for a moment after the app is stopped.
    with tempfile.TemporaryDirectory(prefix="odysseus-smoke-", ignore_cleanup_errors=True) as temp:
        data_dir = Path(temp) / "data"
        try:
            run(args.command, data_dir, timeout=args.timeout)
        except SmokeFailure as failure:
            print(f"Smoke check failed: {failure}\n\n{_log_tail(data_dir)}", file=sys.stderr)
            return 1
    print("Smoke check passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
