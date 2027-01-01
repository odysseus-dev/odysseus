import socket
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import local_searxng  # noqa: E402


def test_same_version_as_docker_and_started_by_both_launchers():
    assert f"-{local_searxng.COMMIT[:9]}@" in (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    for launcher in ("start-macos.sh", "launch-windows.ps1"):
        assert "local_searxng.py" in (ROOT / launcher).read_text(encoding="utf-8")


def test_settings_stay_on_this_computer_with_their_own_secret():
    first, second = (yaml.safe_load(local_searxng.settings_text(8080)) for _ in range(2))
    assert first["server"]["bind_address"] == "127.0.0.1" and first["server"]["port"] == 8080
    assert len(first["server"]["secret_key"]) > 40 and first["server"]["secret_key"] != second["server"]["secret_key"]
    assert "json" in first["search"]["formats"]


def test_installs_nothing_when_a_search_server_is_already_there(monkeypatch, tmp_path):
    monkeypatch.setattr(local_searxng, "install", lambda folder: (_ for _ in ()).throw(AssertionError("installed")))
    monkeypatch.setenv("SEARXNG_INSTANCE", "https://search.example.org")
    assert local_searxng.main(tmp_path) == 0
    with socket.create_server(("127.0.0.1", 0)) as server:
        monkeypatch.setenv("SEARXNG_INSTANCE", f"http://127.0.0.1:{server.getsockname()[1]}")
        assert local_searxng.main(tmp_path) == 0
