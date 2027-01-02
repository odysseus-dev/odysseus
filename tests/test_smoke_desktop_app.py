"""Behavior of the packaged-app smoke check (.github/scripts/smoke_desktop_app.py)."""
import importlib.util
import subprocess
import sys
import textwrap
import urllib.error
import urllib.request
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / ".github" / "scripts" / "smoke_desktop_app.py"
spec = importlib.util.spec_from_file_location("smoke_desktop_app", SCRIPT)
smoke = importlib.util.module_from_spec(spec)
spec.loader.exec_module(smoke)

FAKE_APP = textwrap.dedent(
    """
    import json, os, pathlib, sys
    from http.server import BaseHTTPRequestHandler, HTTPServer

    missing = sys.argv[1:]
    data = pathlib.Path(os.environ["ODYSSEUS_DATA_DIR"])
    (data / "logs").mkdir(parents=True, exist_ok=True)
    (data / "logs" / "app.log").write_text("fake app log line", encoding="utf-8")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({"status": "healthy"}).encode()
            self.send_response(404 if self.path in missing else 200)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    HTTPServer((os.environ["APP_BIND"], int(os.environ["APP_PORT"])), Handler).serve_forever()
    """
)


@pytest.fixture
def fake_app(tmp_path):
    path = tmp_path / "fake_app.py"
    path.write_text(FAKE_APP, encoding="utf-8")
    return [sys.executable, str(path)]


def _port_is_closed(port):
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=2)
    except (urllib.error.URLError, OSError):
        return True
    return False


def test_healthy_app_passes_and_is_stopped(fake_app, tmp_path):
    port = smoke.free_port()
    smoke.run(fake_app, tmp_path / "data", port=port, timeout=30)
    assert _port_is_closed(port)


@pytest.mark.parametrize("path", smoke.REQUIRED_PATHS)
def test_missing_page_or_asset_fails_and_stops_the_app(fake_app, tmp_path, path):
    port = smoke.free_port()
    with pytest.raises(smoke.SmokeFailure, match=path):
        smoke.run([*fake_app, path], tmp_path / "data", port=port, timeout=30)
    assert _port_is_closed(port)


def test_app_that_exits_during_startup_fails_without_waiting_for_the_timeout(tmp_path):
    with pytest.raises(smoke.SmokeFailure, match="exited with code 3"):
        smoke.run([sys.executable, "-c", "raise SystemExit(3)"], tmp_path / "data", timeout=60)


def test_app_that_never_answers_fails_at_the_timeout(tmp_path):
    command = [sys.executable, "-c", "import time; time.sleep(60)"]
    with pytest.raises(smoke.SmokeFailure, match="did not become healthy"):
        smoke.run(command, tmp_path / "data", timeout=2)


def test_command_line_reports_failure_with_the_app_log(fake_app):
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--timeout", "30", "--", *fake_app, "/login"],
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 1
    assert "/login" in result.stderr
    assert "fake app log line" in result.stderr


def test_command_line_reports_success(fake_app):
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--timeout", "30", "--", *fake_app],
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
