"""docker/share-a-folder.sh, run in a terminal against a stand-in docker."""
import os

import pytest

pytestmark = pytest.mark.skipif(os.name == "nt", reason="runs a POSIX shell script")
SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "docker", "share-a-folder.sh")
OVERLAY = "docker/host-workspace.yml"


@pytest.fixture
def install(tmp_path):
    folder = tmp_path / "odysseus"
    (folder / "docker").mkdir(parents=True)
    (folder / OVERLAY).write_text("services: {}\n", encoding="utf-8")
    (folder / ".env").write_text("LLM_HOST=here\nCOMPOSE_FILE=old.yml\n", encoding="utf-8")
    (tmp_path / "home" / "My Projects").mkdir(parents=True)
    (tmp_path / "bin").mkdir()
    return folder


def run(install, *answers, files="docker-compose.yml", up_works=True):
    import pty

    root = install.parent
    listed = ",".join(f"{install}/{name}" for name in files.split(","))
    tool = root / "bin" / "docker"
    tool.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        f"*project.working_dir*) echo '{install}' ;;\n"
        f"*project.config_files*) echo '{listed}' ;;\n"
        "*compose.project*) echo odysseus ;;\n"
        f"*' up '*) echo \"$PWD $*\" >> '{root}/ups'; exit {0 if up_works else 1} ;;\n"
        "*'id -u'*) id -u ;;\n"
        "esac\n", encoding="utf-8")
    tool.chmod(0o755)
    env = {**os.environ, "PATH": f"{root}/bin:{os.environ['PATH']}", "HOME": str(root / "home")}
    child, terminal = pty.fork()
    if child == 0:
        os.execve("/bin/sh", ["sh", SCRIPT, "abc123"], env)
    os.write(terminal, "".join(f"{answer}\n" for answer in answers).encode())
    output = b""
    while True:
        try:
            chunk = os.read(terminal, 4096)
        except OSError:
            break
        if not chunk:
            break
        output += chunk
    os.waitpid(child, 0)
    return output.decode()


def test_shares_the_chosen_folder_and_keeps_other_settings(install):
    folder = os.path.realpath(install.parent / "home" / "My Projects")
    output = run(install, "~/My Projects", "y", files="docker-compose.yml,docker/gpu.nvidia.yml")
    assert (install / ".env").read_text(encoding="utf-8") == (
        "LLM_HOST=here\n"
        f"COMPOSE_FILE='docker-compose.yml:docker/gpu.nvidia.yml:{OVERLAY}'\n"
        f"ODYSSEUS_HOST_WORKSPACE_DIR='{folder}'\n")
    assert f"new chats start in {folder}" in output
    assert (install.parent / "ups").read_text(encoding="utf-8").startswith(f"{install} compose -p odysseus up -d")
    assert not list(install.glob(".env.backup*"))


def test_none_stops_sharing(install):
    output = run(install, "none", files=f"docker-compose.yml,{OVERLAY}")
    assert (install / ".env").read_text(encoding="utf-8") == "LLM_HOST=here\nCOMPOSE_FILE='docker-compose.yml'\n"
    assert "Nothing on this computer is shared" in output


@pytest.mark.parametrize("answers", [("", "n"), ("", ""), ("/", "y"), ("/no/such/folder", "y")])
def test_nothing_changes_without_a_yes_and_a_real_folder(install, answers):
    before = (install / ".env").read_text(encoding="utf-8")
    assert "Nothing was changed." in run(install, *answers)
    assert (install / ".env").read_text(encoding="utf-8") == before
    assert not (install.parent / "ups").exists()


def test_a_failed_restart_puts_the_old_settings_back(install):
    before = (install / ".env").read_text(encoding="utf-8")
    assert "the old settings are back" in run(install, "", "y", up_works=False)
    assert (install / ".env").read_text(encoding="utf-8") == before
    assert len((install.parent / "ups").read_text(encoding="utf-8").splitlines()) == 2


def test_the_window_offers_sharing_only_in_docker(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routes import workspace_routes

    monkeypatch.setattr(workspace_routes, "owner_is_admin_or_single_user", lambda owner: True)
    monkeypatch.setattr(workspace_routes, "running_in_container", lambda: False)
    app = FastAPI()
    app.include_router(workspace_routes.setup_workspace_routes())
    client = TestClient(app)
    assert client.get("/api/workspace/share").json() == {"available": False}
    monkeypatch.setattr(workspace_routes, "running_in_container", lambda: True)
    monkeypatch.setattr(workspace_routes, "container_id", lambda: "abc123")
    monkeypatch.setenv("ODYSSEUS_WORKSPACE_HOST_ROOT", "/Users/me")
    data = client.get("/api/workspace/share").json()
    assert data["shared"] == "/Users/me"
    assert "docker/share-a-folder.sh" in data["command"] and "docker/share-a-folder.ps1" in data["windows_command"]
    monkeypatch.setattr(workspace_routes, "owner_is_admin_or_single_user", lambda owner: False)
    assert client.get("/api/workspace/share").status_code == 403


def test_a_shared_folder_can_be_typed_as_it_is_called_on_the_computer(monkeypatch, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routes import workspace_routes

    (tmp_path / "Notes").mkdir()
    monkeypatch.setattr(workspace_routes, "owner_is_admin_or_single_user", lambda owner: True)
    monkeypatch.setenv("ODYSSEUS_WORKSPACE_HOST_ROOT", "/Users/me")
    monkeypatch.setenv("ODYSSEUS_WORKSPACE_CONTAINER_ROOT", str(tmp_path))
    app = FastAPI()
    app.include_router(workspace_routes.setup_workspace_routes())
    client = TestClient(app)
    expected = os.path.realpath(tmp_path / "Notes")
    assert client.get("/api/workspace/vet", params={"path": "/Users/me/Notes"}).json() == {"ok": True, "path": expected}
    assert client.get("/api/workspace/browse", params={"path": "/Users/me/Notes"}).json()["path"] == expected
