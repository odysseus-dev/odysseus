"""Static regressions for Docker/devops hardening contracts."""

import ast
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
import yaml
from starlette.applications import Starlette
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
COMPOSE_FILES = [
    ROOT / "docker-compose.yml",
    ROOT / "docker-compose.gpu-nvidia.yml",
    ROOT / "docker-compose.gpu-amd.yml",
]
HOST_DOCKER_OVERLAY = ROOT / "docker" / "host-docker.yml"
HOST_WORKSPACE_OVERLAY = ROOT / "docker" / "host-workspace.yml"
HOST_NETWORK_OVERLAY = ROOT / "docker" / "host-network.yml"
TEST_DOCS = [
    ROOT / "tests" / "README.md",
    ROOT / "tests" / "TESTING_STANDARD.md",
    ROOT / "tests" / "LAYOUT_INVENTORY.md",
]


def _compose_env_names(path: Path) -> set[str]:
    compose = yaml.safe_load(path.read_text(encoding="utf-8"))
    env = compose["services"]["odysseus"]["environment"]
    return {entry.split("=", 1)[0] for entry in env}


def _upload_limit_env_names() -> set[str]:
    source = (ROOT / "src" / "upload_limits.py").read_text(encoding="utf-8")
    return set(re.findall(r'"(ODYSSEUS_[A-Z_]*BYTES)"', source)) | {
        "ODYSSEUS_CHAT_UPLOAD_MAX_BYTES"
    }


def _cors_allow_methods() -> list[str]:
    tree = ast.parse((ROOT / "app.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            names = [target.id for target in node.targets if isinstance(target, ast.Name)]
            if "CORS_ALLOW_METHODS" in names:
                return ast.literal_eval(node.value)
    raise AssertionError("CORS_ALLOW_METHODS not found")


def test_compose_files_forward_every_upload_limit_env_var():
    expected = _upload_limit_env_names()
    assert expected
    for path in COMPOSE_FILES:
        assert expected <= _compose_env_names(path), path.name


def test_compose_files_forward_companion_base_url():
    for path in COMPOSE_FILES:
        assert "COMPANION_BASE_URL" in _compose_env_names(path), path.name


def test_compose_files_forward_first_token_timeout():
    # The local first-event watchdog (src/llm_core.py) reads this from the
    # process environment, so a Docker install can only reach it when the
    # compose files forward it from the host .env.
    for path in COMPOSE_FILES:
        assert "ODYSSEUS_FIRST_TOKEN_TIMEOUT" in _compose_env_names(path), path.name


@pytest.mark.parametrize("path", COMPOSE_FILES, ids=lambda path: path.name)
def test_compose_forwards_background_task_settings(path):
    compose = yaml.safe_load(path.read_text(encoding="utf-8"))
    env = compose["services"]["odysseus"]["environment"]
    defaults = {
        "BACKGROUND_TASK_FOREGROUND_GATE": "true",
        "BACKGROUND_TASK_QUIET_MS": "1500",
        "BACKGROUND_TASK_MAX_WAIT_SECONDS": "0",
        "BACKGROUND_TASK_BROWSER_ACTIVE_SECONDS": "45",
    }
    for key, default in defaults.items():
        values = [item for item in env if item.startswith(f"{key}=")]
        assert values == [f"{key}=${{{key}:-{default}}}"]


@pytest.mark.parametrize("path", COMPOSE_FILES, ids=lambda path: path.name)
def test_compose_uses_independent_storage_roots(path):
    service = yaml.safe_load(path.read_text(encoding="utf-8"))["services"]["odysseus"]
    mounts = {target: source for source, target, _ in
              (entry.rsplit(":", 2) for entry in service["volumes"])}
    assert mounts["/app/data"] == "${APP_DATA_DIR:-./data}"
    for child, target in (("ssh", "/app/.ssh"), ("local", "/app/.local"),
                          ("huggingface", "/app/.cache/huggingface")):
        assert mounts[target] == "${APP_COOKBOOK_DIR:-./cookbook-data}/" + child
    assert all(not source.startswith(mounts["/app/data"] + "/") for source in mounts.values())
    assert "ODYSSEUS_COMPOSE_SPLIT_STORAGE=1" in service["environment"]
    assert "ODYSSEUS_BROWSER_MCP_CACHE=/app/.local/playwright-mcp-cache" in service["environment"]
    for ignore in (".gitignore", ".dockerignore"):
        assert "/cookbook-data/" in (ROOT / ignore).read_text(encoding="utf-8").splitlines()


@pytest.fixture
def old_install(monkeypatch, tmp_path):
    """An app folder as an older Compose install leaves it, on the new mounts."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("container_setup", ROOT / "docker/container_setup.py")
    setup = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(setup)
    monkeypatch.setattr(setup, "APP", tmp_path)
    monkeypatch.setenv("ODYSSEUS_COMPOSE_SPLIT_STORAGE", "1")
    for path in (".ssh", ".local", ".cache/huggingface", "data/ssh", "data/local/bin", "data/huggingface/hub"):
        (tmp_path / path).mkdir(parents=True)
    key = tmp_path / "data/ssh/id_ed25519"
    key.write_text("key", encoding="utf-8")
    key.chmod(0o600)
    (tmp_path / "data/local/bin/tool").write_text("tool", encoding="utf-8")
    (tmp_path / "data/huggingface/hub/model").write_text("model", encoding="utf-8")
    return setup, tmp_path


def test_compose_upgrade_takes_over_the_old_cookbook_folders(old_install):
    setup, app = old_install
    setup.move_cookbook_storage()
    _assert_cookbook_moved(app)


def _assert_cookbook_moved(app):
    assert (app / ".local/.odysseus-storage").read_text(encoding="utf-8") == "done"
    assert (app / ".ssh/id_ed25519").read_text(encoding="utf-8") == "key"
    assert (app / ".ssh/id_ed25519").stat().st_mode & 0o777 == 0o600
    assert (app / ".local/bin/tool").read_text(encoding="utf-8") == "tool"
    assert not list((app / "data/ssh").iterdir()) and not list((app / "data/local").iterdir())
    # Models can be hundreds of GB, so they are linked, not copied.
    assert (app / ".cache/huggingface/hub").is_symlink()
    assert (app / ".cache/huggingface/hub/model").read_text(encoding="utf-8") == "model"


@pytest.mark.parametrize("place", [".ssh", ".local", ".cache/huggingface"])
def test_compose_upgrade_after_interrupted_access_check(old_install, place):
    setup, app = old_install
    (app / place / ".odysseus-access-test").write_bytes(b"odysseus")
    setup.move_cookbook_storage()
    _assert_cookbook_moved(app)


@pytest.mark.parametrize("state", ["moving", "done"])
def test_compose_upgrade_interrupted_marker_write(old_install, state):
    setup, app = old_install
    # Exit without cleanup after the flush, leaving the temporary file on disk.
    script = """
import os
import sys
from pathlib import Path

import container_setup as setup

setup.APP = Path(sys.argv[1])
fsync = os.fsync

def interrupt(fd):
    fsync(fd)
    os.lseek(fd, 0, os.SEEK_SET)
    if os.read(fd, 64) == sys.argv[2].encode():
        os._exit(42)

os.fsync = interrupt
setup.move_cookbook_storage()
"""
    result = subprocess.run([sys.executable, "-c", script, str(app), state], cwd=ROOT / "docker")
    assert result.returncode == 42
    marker = app / ".local/.odysseus-storage"
    if state == "moving":
        assert not marker.exists()
    else:
        assert marker.read_text(encoding="utf-8") == "moving"
    setup.move_cookbook_storage()
    _assert_cookbook_moved(app)


@pytest.mark.parametrize("stage", ["before", "partial", "complete"])
def test_compose_upgrade_resumes_empty_marker(old_install, monkeypatch, stage):
    setup, app = old_install
    if stage == "partial":
        _stop_the_move_in_local(setup, monkeypatch)
    elif stage == "complete":
        setup.move_cookbook_storage()
    (app / ".local/.odysseus-storage").write_bytes(b"")
    setup.move_cookbook_storage()
    _assert_cookbook_moved(app)


def test_compose_upgrade_empty_marker_keeps_both_keys(old_install, monkeypatch):
    setup, app = old_install
    _stop_the_move_in_local(setup, monkeypatch)
    (app / ".local/.odysseus-storage").write_bytes(b"")
    old = app / "data/ssh/id_ed25519"
    old.write_text("new", encoding="utf-8")
    with pytest.raises(setup.StartupError, match="id_ed25519 is not the same"):
        setup.move_cookbook_storage()
    assert old.read_text(encoding="utf-8") == "new"
    assert (app / ".ssh/id_ed25519").read_text(encoding="utf-8") == "key"


def test_compose_upgrade_huggingface_conflict_without_marker(old_install):
    setup, app = old_install
    new = app / ".cache/huggingface/hub"
    new.mkdir()
    (new / "model").write_text("other", encoding="utf-8")
    with pytest.raises(setup.StartupError, match="huggingface.*both hold files") as error:
        setup.move_cookbook_storage()
    assert "Do not empty" in str(error.value)
    assert "links" in str(error.value)
    assert (new / "model").read_text(encoding="utf-8") == "other"
    assert (app / "data/huggingface/hub/model").read_text(encoding="utf-8") == "model"
    assert (app / "data/ssh/id_ed25519").is_file() and (app / "data/local/bin/tool").is_file()
    assert not list((app / ".local").iterdir()) and not list((app / ".ssh").iterdir())


def test_compose_upgrade_goes_on_after_an_interruption(old_install, monkeypatch):
    setup, app = old_install
    copy = setup.shutil.copytree

    def full_disk(source, target, **options):
        copy(source, target, **options)
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(setup.shutil, "copytree", full_disk)
    with pytest.raises(setup.StartupError, match="No space left"):
        setup.move_cookbook_storage()
    assert (app / "data/local/bin/tool").read_text(encoding="utf-8") == "tool"
    monkeypatch.setattr(setup.shutil, "copytree", copy)
    setup.move_cookbook_storage()
    assert (app / ".local/bin/tool").read_text(encoding="utf-8") == "tool"
    assert not list(app.glob(".*/.moving-*"))


def _stop_the_move_in_local(setup, monkeypatch):
    """Stop the first start after ssh has moved, as a full disk does."""
    with monkeypatch.context() as patch:
        def full_disk(source, target, **options):
            raise OSError(28, "No space left on device", str(source))

        patch.setattr(setup.shutil, "copytree", full_disk)
        with pytest.raises(setup.StartupError, match="No space left"):
            setup.move_cookbook_storage()


@pytest.mark.parametrize("name", ["id_ed25519", "config"])
def test_compose_upgrade_retry_keeps_a_file_changed_in_the_old_folder(old_install, monkeypatch, name):
    setup, app = old_install
    (app / "data/ssh" / name).write_text("first", encoding="utf-8")
    _stop_the_move_in_local(setup, monkeypatch)
    assert not (app / "data/ssh" / name).exists()
    # Back on the old version, the user makes a new one.
    (app / "data/ssh" / name).write_text("newer", encoding="utf-8")
    with pytest.raises(setup.StartupError, match=f"data.ssh.{name} is not the same"):
        setup.move_cookbook_storage()
    assert (app / "data/ssh" / name).read_text(encoding="utf-8") == "newer"
    assert (app / ".ssh" / name).read_text(encoding="utf-8") == "first"


@pytest.mark.parametrize("change", ["edited", "added", "link"])
def test_compose_upgrade_retry_changes_nothing_when_a_folder_differs(old_install, change):
    setup, app = old_install
    old, new = app / "data/local/bin", app / ".local/bin"
    shutil.copytree(old, new)
    (old / "a-same").write_text("same", encoding="utf-8")
    (new / "a-same").write_text("same", encoding="utf-8")
    (app / ".local/.odysseus-storage").write_text("moving", encoding="utf-8")
    path = old / {"edited": "tool", "added": "tool2", "link": "tool-link"}[change]
    if change == "link":
        # Both links lead to the same content, but they are not the same link.
        path.symlink_to("tool")
        (new / path.name).symlink_to("a-same")
        (new / "a-same").write_text("tool", encoding="utf-8")
        (old / "a-same").write_text("tool", encoding="utf-8")
    else:
        path.write_text("newer", encoding="utf-8")

    def contents(folder):
        return {item.name: os.readlink(item) if item.is_symlink() else item.read_text(encoding="utf-8")
                for item in folder.iterdir()}

    before = contents(old), contents(new)
    with pytest.raises(setup.StartupError, match=re.escape(str(path))):
        setup.move_cookbook_storage()
    assert (contents(old), contents(new)) == before


def test_compose_upgrade_goes_on_after_a_partly_deleted_folder(old_install, monkeypatch):
    setup, app = old_install
    old = app / "data/local/bin"
    (old / "other").write_text("other", encoding="utf-8")
    (old / "link").symlink_to("missing")
    remove = setup.shutil.rmtree

    def interrupted(path, *args, **options):
        if Path(path) != old:
            return remove(path, *args, **options)
        (old / "other").unlink()
        raise OSError(5, "Input/output error", str(old / "tool"))

    with monkeypatch.context() as patch:
        patch.setattr(setup.shutil, "rmtree", interrupted)
        with pytest.raises(setup.StartupError, match="Input/output error"):
            setup.move_cookbook_storage()
    assert (old / "tool").is_file() and not (old / "other").exists()
    setup.move_cookbook_storage()
    assert not old.exists()
    assert (app / ".local/bin/tool").read_text(encoding="utf-8") == "tool"
    assert (app / ".local/bin/other").read_text(encoding="utf-8") == "other"
    assert os.readlink(app / ".local/bin/link") == "missing"


def test_compose_upgrade_after_a_rollback_ignores_the_copied_marker(old_install):
    setup, app = old_install
    (app / "data/local/.odysseus-storage").write_text("done", encoding="utf-8")
    setup.move_cookbook_storage()
    assert (app / ".local/bin/tool").read_text(encoding="utf-8") == "tool"
    assert not list((app / "data/local").iterdir())


@pytest.mark.parametrize("collected", [False, True])
def test_compose_upgrade_names_the_file_that_failed(old_install, monkeypatch, collected):
    setup, app = old_install
    tool = str(app / "data/local/bin/tool")

    def failed(source, target, **options):
        if collected:
            raise shutil.Error([(tool, str(target), "[Errno 28] No space left on device")])
        raise OSError(28, "No space left on device", tool)

    monkeypatch.setattr(setup.shutil, "copytree", failed)
    with pytest.raises(setup.StartupError, match=re.escape(tool) + ".*No space left"):
        setup.move_cookbook_storage()


def test_files_put_in_the_data_folder_later_are_not_taken_over(old_install):
    setup, app = old_install
    setup.move_cookbook_storage()
    (app / "data/ssh/config").write_text("ProxyCommand anything", encoding="utf-8")
    setup.move_cookbook_storage()
    assert not (app / ".ssh/config").exists()


@pytest.mark.parametrize("name, place", [("ssh", ".ssh"), ("local", ".local"), ("huggingface", ".cache/huggingface")])
def test_compose_upgrade_never_overwrites_files(old_install, name, place):
    setup, app = old_install
    (app / place / ".odysseus-access-test").touch()
    (app / place / "existing").write_text("keep", encoding="utf-8")
    with pytest.raises(setup.StartupError, match="both hold files"):
        setup.move_cookbook_storage()
    assert (app / place / "existing").read_text(encoding="utf-8") == "keep"
    assert (app / "data/ssh/id_ed25519").is_file()
    assert not (app / ".local/.odysseus-storage").exists()


def test_direct_docker_launches_are_left_alone(old_install, monkeypatch):
    setup, app = old_install
    monkeypatch.delenv("ODYSSEUS_COMPOSE_SPLIT_STORAGE")
    setup.move_cookbook_storage()
    assert (app / "data/ssh/id_ed25519").is_file()


def test_default_compose_files_do_not_mount_host_docker_socket():
    for path in COMPOSE_FILES:
        text = path.read_text(encoding="utf-8")
        assert "/var/run/docker.sock" not in text, path.name


def test_browser_image_includes_multilingual_font_support():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")

    # Headless Chromium must be able to render user/generated CJK text. A
    # generic sans-serif declaration cannot help when the image has no glyph
    # provider at all.
    assert "fonts-noto-cjk" in dockerfile
    assert "fontconfig" in dockerfile


def test_dockerfile_defines_healthcheck_for_bridge_and_host_network_modes():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")

    command = dockerfile.split("HEALTHCHECK ", 1)[1].splitlines()[1].strip()
    assert command.startswith("CMD ")
    shell, flag, script = json.loads(command.removeprefix("CMD "))
    assert (shell, flag) == ("sh", "-c")
    assert "/api/health" in script
    assert "ODYSSEUS_CONTAINER_NETWORK_MODE" in script
    assert '--noproxy "*"' in script
    assert "-fsSg" in script
    assert "http://[::1]:" in script
    assert "http://[${host}]:" in script
    assert "DOCKER_CLI_SHA256_AMD64=" in dockerfile
    assert "DOCKER_CLI_SHA256_ARM64=" in dockerfile
    assert "sha256sum -c /tmp/docker.tgz.sha256" in dockerfile
    assert "chmod 0755 /usr/local/bin/entrypoint.sh /usr/local/bin/repair-ownership.py" in dockerfile
    assert "chmod 0644 /etc/chromium/policies/managed/odysseus-emudhra.json" in dockerfile


def test_searxng_healthchecks_bypass_proxy_and_compose_runs_non_root():
    searxng_df = (ROOT / "docker" / "searxng" / "Dockerfile").read_text(encoding="utf-8")
    assert "ProxyHandler({})" in searxng_df
    assert "http://127.0.0.1:8080/healthz" in searxng_df
    assert "USER 977:977" in searxng_df

    for path in COMPOSE_FILES:
        compose = yaml.safe_load(path.read_text(encoding="utf-8"))
        service = compose["services"]["searxng"]
        assert service["user"] == "${SEARXNG_UID:-977}:${SEARXNG_GID:-977}"
        assert service["cap_drop"] == ["ALL"]
        assert "cap_add" not in service
        assert service["security_opt"] == ["no-new-privileges:true"]
        hc = service["healthcheck"]["test"]
        cmd = " ".join(hc) if isinstance(hc, list) else str(hc)
        assert "ProxyHandler({})" in cmd, path.name
        assert "http://127.0.0.1:8080/healthz" in cmd, path.name


def test_docker_entrypoint_supports_direct_non_root_execution():
    script = (ROOT / "docker" / "entrypoint.sh").read_text(encoding="utf-8")

    assert 'if [ "$(id -u)" -eq 0 ]; then' in script
    assert "validate_non_root_id PUID" in script
    assert "validate_non_root_id PGID" in script
    assert 'groupmod -g "$PGID" odysseus' in script
    assert 'usermod_no_home_walk odysseus -u "$PUID" -g "$PGID"' in script
    assert 'usermod_no_home_walk "$ODY_USER" -g "$PGID"' in script
    assert '"/usr/local/bin/repair-ownership.py"' in script or "/usr/local/bin/repair-ownership.py" in script
    assert '"$PYTHON_BIN" -I /usr/local/bin/container-setup.py </dev/null' in script
    assert "/app/setup.py || true" not in script
    assert 'exec "$@"' in script


def test_host_docker_overlay_mounts_socket_and_adds_docker_group():
    overlay = yaml.safe_load(HOST_DOCKER_OVERLAY.read_text(encoding="utf-8"))
    service = overlay["services"]["odysseus"]

    assert "/var/run/docker.sock:/var/run/docker.sock" in service["volumes"]
    assert "${DOCKER_GID:-963}" in service["group_add"]
    assert "ODYSSEUS_ENABLE_HOST_DOCKER=true" in service["environment"]


def test_host_workspace_overlay_mounts_explicit_host_workspace():
    overlay = yaml.safe_load(HOST_WORKSPACE_OVERLAY.read_text(encoding="utf-8"))
    service = overlay["services"]["odysseus"]

    assert (
        "${ODYSSEUS_HOST_WORKSPACE_DIR:?set ODYSSEUS_HOST_WORKSPACE_DIR}:${ODYSSEUS_HOST_WORKSPACE_MOUNT:-/host/workspace}:rw,z"
        in service["volumes"]
    )
    assert (
        "ODYSSEUS_HOST_WORKSPACE_MOUNT=${ODYSSEUS_HOST_WORKSPACE_MOUNT:-/host/workspace}"
        in service["environment"]
    )


def test_host_network_overlay_uses_host_namespace_without_port_mapping():
    text = HOST_NETWORK_OVERLAY.read_text(encoding="utf-8")

    assert "network_mode: host" in text
    assert "ports: !reset []" in text
    assert "SEARXNG_INSTANCE=${ODYSSEUS_HOST_NETWORK_SEARXNG_INSTANCE:-http://127.0.0.1:8080}" in text
    assert "CHROMADB_HOST=${ODYSSEUS_HOST_NETWORK_CHROMADB_HOST:-127.0.0.1}" in text
    assert "CHROMADB_PORT=${ODYSSEUS_HOST_NETWORK_CHROMADB_PORT:-8100}" in text
    assert "ODYSSEUS_CONTAINER_NETWORK_MODE=host" in text
    assert '--port "$${APP_PORT:-7011}"' in text


def test_docker_entrypoint_gates_socket_group_plumbing_on_explicit_opt_in():
    script = (ROOT / "docker" / "entrypoint.sh").read_text(encoding="utf-8")
    block_start = script.index("DOCKER_SOCK=\"${DOCKER_SOCK:-/var/run/docker.sock}\"")
    block_end = script.index("/usr/local/bin/repair-ownership.py", block_start)
    socket_group_block = script[block_start:block_end]

    opt_in_check = socket_group_block.index(
        "[ \"${ODYSSEUS_ENABLE_HOST_DOCKER:-}\" = \"true\" ]"
    )
    socket_check = socket_group_block.index("[ -S \"$DOCKER_SOCK\" ]")
    stat_socket = socket_group_block.index("stat -c")
    add_group = socket_group_block.index("groupadd -g")
    add_user_group = socket_group_block.index("usermod -aG")

    assert opt_in_check < socket_check < stat_socket < add_group < add_user_group


def test_docker_entrypoint_does_not_resolve_root_commands_from_app_local_path():
    script = (ROOT / "docker" / "entrypoint.sh").read_text(encoding="utf-8")
    path_export = script.index('export PATH="$USER_PATH"')
    gosu_capture = script.index('GOSU_BIN="$(command -v gosu)"')
    python_capture = script.index('PYTHON_BIN="$(command -v python)"')
    repair_call = script.index('"$PYTHON_BIN" -I /usr/local/bin/repair-ownership.py')
    setup_call = script.index('"$GOSU_BIN" "$ODY_USER" "$PYTHON_BIN" -I /usr/local/bin/container-setup.py')
    final_exec = script.index('exec "$GOSU_BIN" "$ODY_USER" "$@"')

    assert gosu_capture < repair_call < path_export < setup_call
    assert python_capture < repair_call < path_export < setup_call
    assert final_exec > path_export


@pytest.mark.skipif(os.name == "nt" or not shutil.which("sh"), reason="needs a POSIX host")
@pytest.mark.parametrize("uid", ["0", "1000"])
def test_docker_entrypoint_runs_no_command_of_the_service_user_as_root(tmp_path, uid):
    """The service user can write /app/.local/bin and could leave a command there."""
    system, personal, log = tmp_path / "system", tmp_path / "personal", tmp_path / "log"
    script = tmp_path / "entrypoint.sh"
    script.write_text((ROOT / "docker" / "entrypoint.sh").read_text(encoding="utf-8")
                      .replace("/app/.local/bin", str(personal)), encoding="utf-8")

    def command(folder, name, body):
        folder.mkdir(exist_ok=True)
        (folder / name).write_text(f"#!{shutil.which('sh')}\n{body}\n", encoding="utf-8")
        (folder / name).chmod(0o755)

    command(system, "id", f'[ "$1" = -u ] && echo {uid} || echo 1000')
    command(system, "getent", 'echo "odysseus:x:1000:1000::/app:/bin/sh"')
    command(system, "cut", f'exec {shutil.which("cut")} "$@"')
    command(system, "python", "exit 0")
    command(system, "install", "exit 0")
    command(system, "gosu", 'shift; SERVICE_USER=yes exec "$@"')
    started_by = "${SERVICE_USER:-root}" if uid == "0" else "yes"
    for name in ("id", "getent", "cut", "python", "install", "gosu", "usermod", "stat", "uvicorn"):
        command(personal, name, f'echo "{name} {started_by}" >> "{log}"')

    done = subprocess.run([shutil.which("sh"), str(script), "uvicorn"], env={"PATH": str(system)},
                          capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    assert log.read_text(encoding="utf-8").splitlines() == ["uvicorn yes"]


def _load_repair_ownership_module():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "odysseus_repair_ownership", ROOT / "docker" / "repair_ownership.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_repair_ownership_fails_closed_without_mountinfo(monkeypatch, capsys):
    mod = _load_repair_ownership_module()

    def missing_mountinfo():
        raise FileNotFoundError("mountinfo unavailable")

    monkeypatch.setattr(mod, "load_mounts", missing_mountinfo)
    monkeypatch.setattr(mod.os, "fchown", lambda *args: pytest.fail("unexpected ownership change"))
    monkeypatch.setattr("sys.argv", ["repair-ownership", "--uid", "1000", "--gid", "1000"])
    assert mod.main() == 1
    assert "mountinfo unavailable" in capsys.readouterr().err


def test_repair_ownership_reports_partial_root_alignment(monkeypatch, capsys):
    from types import SimpleNamespace

    mod = _load_repair_ownership_module()
    monkeypatch.setattr(mod, "plan_repairs", lambda *args: [("data", 10, 0, 0, False), ("logs", 11, 0, 0, False)])

    def fail_on_second_root(fd, uid, gid):
        if fd == 11:
            raise OSError("read-only volume")

    monkeypatch.setattr(
        mod, "os", SimpleNamespace(
            fstat=lambda fd: SimpleNamespace(st_uid=0, st_gid=0),
            fchown=fail_on_second_root,
        )
    )
    monkeypatch.setattr("sys.argv", ["repair-ownership", "--uid", "1000", "--gid", "1000"])
    assert mod.main() == 1
    output = capsys.readouterr().err
    assert "/app/logs: read-only volume" in output
    assert "Directory roots already changed: /app/data (0:0 to 1000:1000)" in output


APP_MOUNT_ID = 1
DATA_MOUNT_ID = 50


def _plan_with_whole_filesystem_data_volume(monkeypatch, tmp_path, uid, gid):
    """Run plan_repairs on a scratch /app whose data dir is a whole-filesystem mount.

    The mountinfo root field is "/" for a bind of a dedicated disk or dataset,
    which is the same string a bind of the host root produces.
    """
    mod = _load_repair_ownership_module()
    app = tmp_path / "app"
    for rel in (*mod.IMAGE_DIRS, *mod.VOLUME_DIRS):
        (app / rel).mkdir(parents=True, exist_ok=True)
    data_inode = (app / "data").stat().st_ino
    real_open_dir = mod.open_dir

    def open_dir(path, stack, parent=None):
        if path == "/" and parent is None:
            return real_open_dir(str(tmp_path), stack)
        return real_open_dir(path, stack, parent)

    def mount_id(fd):
        return DATA_MOUNT_ID if os.fstat(fd).st_ino == data_inode else APP_MOUNT_ID

    # The scratch image roots represent already aligned directories. Model
    # their ownership independently of the test runner's numeric UID/GID.
    from unittest.mock import Mock
    from types import SimpleNamespace
    simulated_os = Mock(wraps=os)
    simulated_os.fstat.side_effect = lambda fd: (
        os.fstat(fd) if os.fstat(fd).st_ino == data_inode
        else SimpleNamespace(st_uid=uid, st_gid=gid)
    )
    monkeypatch.setattr(mod, "os", simulated_os)
    monkeypatch.setattr(mod, "open_dir", open_dir)
    monkeypatch.setattr(mod, "mount_id", mount_id)
    monkeypatch.setattr(mod, "trusted_parent", lambda *args: None)
    monkeypatch.setattr(mod, "load_mounts", lambda: {
        APP_MOUNT_ID: ("/", "/"),
        DATA_MOUNT_ID: ("/", "/app/data"),
    })
    from contextlib import ExitStack

    with ExitStack() as stack:
        return mod.plan_repairs(stack, uid, gid)


def test_repair_ownership_accepts_whole_filesystem_volume_with_matching_owner(monkeypatch, tmp_path):
    planned = _plan_with_whole_filesystem_data_volume(
        monkeypatch, tmp_path, os.getuid(), os.getgid()
    )
    assert planned == []


def test_repair_ownership_refuses_chown_of_whole_filesystem_volume(monkeypatch, tmp_path):
    with pytest.raises(ValueError, match=r"/app/data: expected a dedicated application volume"):
        _plan_with_whole_filesystem_data_volume(
            monkeypatch, tmp_path, os.getuid() + 1, os.getgid() + 1
        )


@pytest.mark.skipif(shutil.which("docker") is None, reason="Docker CLI is unavailable")
def test_docker_entrypoint_cache_parent_with_nested_volume():
    """Run the real entrypoint against a disposable nested-volume layout."""
    image = os.environ.get("ODYSSEUS_DOCKER_TEST_IMAGE", "odysseus-odysseus:latest")
    if subprocess.run(
        ["docker", "image", "inspect", image],
        capture_output=True,
        text=True,
        check=False,
    ).returncode != 0:
        pytest.skip(f"Docker test image is unavailable: {image}")

    volume = f"odysseus-cache-parent-test-{uuid.uuid4().hex}"
    subprocess.run(
        ["docker", "volume", "create", volume],
        capture_output=True,
        text=True,
        check=True,
    )
    try:
        subprocess.run(
            [
                "docker", "run", "--rm", "--pull=never",
                "--network", "none", "--entrypoint", "sh",
                "-v", f"{volume}:/fixture",
                image,
                "-c",
                "mkdir -p /fixture/nested && "
                "touch /fixture/nested/sentinel /fixture/nested/sentinel_u1000 && "
                "chown 1000:1000 /fixture/nested/sentinel_u1000",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        result = subprocess.run(
            [
                "docker", "run", "--rm", "--pull=never",
                "--network", "none", "-e", "ODYSSEUS_ADMIN_PASSWORD=acceptance-fixture-only",
                "-e", "PUID=23456",
                "-e", "PGID=23456",
                "-v", f"{volume}:/app/.cache/huggingface",
                image,
                "sh", "-c",
                "mkdir -p /app/.cache/vllm && "
                "touch /app/.cache/vllm/probe && "
                "printf 'CACHE_TEST %s %s %s %s %s\\n' "
                "\"$(stat -c %u:%g /app/.cache)\" "
                "\"$(stat -c %u:%g /app/.cache/vllm/probe)\" "
                "\"$(stat -c %u:%g /app/.cache/huggingface)\" "
                "\"$(stat -c %u:%g /app/.cache/huggingface/nested/sentinel)\" "
                "\"$(stat -c %u:%g /app/.cache/huggingface/nested/sentinel_u1000)\"",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
    finally:
        subprocess.run(
            ["docker", "volume", "rm", "-f", volume],
            capture_output=True,
            text=True,
            check=False,
        )

    assert "CACHE_TEST 23456:23456 23456:23456 23456:23456 0:0 1000:1000" in result.stdout


@pytest.mark.skipif(shutil.which("docker") is None, reason="Docker CLI is unavailable")
def test_docker_entrypoint_enforces_non_root_ids_existing_gid_and_symlink_safety():
    """Verify PUID/PGID validation, PGID=100, and no leaf ownership changes."""
    image = os.environ.get("ODYSSEUS_DOCKER_TEST_IMAGE", "odysseus-odysseus:latest")
    if subprocess.run(
        ["docker", "image", "inspect", image],
        capture_output=True,
        text=True,
        check=False,
    ).returncode != 0:
        pytest.skip(f"Docker test image is unavailable: {image}")

    # 1. Zero and non-numeric IDs must fail closed.
    for env_args in (
        ["-e", "PUID=0", "-e", "PGID=1000"],
        ["-e", "PUID=1000", "-e", "PGID=0"],
        ["-e", "PUID=abc", "-e", "PGID=1000"],
        ["-e", "PUID=01000", "-e", "PGID=1000"],
    ):
        res = subprocess.run(
            ["docker", "run", "--rm", "--pull=never", *env_args, image, "id"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode != 0, f"expected fail-closed for {env_args}: {res.stdout}"

    # 2. PUID=1000 + existing non-default PGID=100 (users) must apply gid=100.
    pgid_res = subprocess.run(
        [
            "docker", "run", "--rm", "--pull=never",
            "--network", "none", "-e", "ODYSSEUS_ADMIN_PASSWORD=acceptance-fixture-only",
            "-e", "PUID=1000", "-e", "PGID=100", image, "id",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "uid=1000(odysseus) gid=100(users)" in pgid_res.stdout

    # Directory-only initialization leaves every descendant unchanged.
    volume = f"odysseus-ownership-test-{uuid.uuid4().hex}"
    subprocess.run(["docker", "volume", "create", volume], check=True, capture_output=True)
    try:
        fixture = [
            "docker", "run", "--rm", "--pull=never", "--network", "none",
            "-v", f"{volume}:/app/data", "--entrypoint", "sh", image,
        ]
        subprocess.run(
            [*fixture, "-ec", "mkdir /app/data/subdir; touch /app/data/subdir/file; "
             "ln /app/data/subdir/file /app/data/alias; ln -s subdir/file /app/data/link"],
            check=True, capture_output=True,
        )
        result = subprocess.run(
            [
                "docker", "run", "--rm", "--pull=never", "--network", "none",
                "-v", f"{volume}:/app/data", "-e", "PUID=1042", "-e", "PGID=1042",
                "-e", "ODYSSEUS_ADMIN_PASSWORD=acceptance-fixture-only",
                image, "stat", "-c", "%u:%g %n", "/app/data", "/app/data/subdir",
                "/app/data/subdir/file", "/app/data/alias", "/app/data/link",
            ],
            check=True, capture_output=True, text=True,
        )
        assert "1042:1042 /app/data\n" in result.stdout
        for path in ("subdir", "subdir/file", "alias", "link"):
            assert f"0:0 /app/data/{path}\n" in result.stdout
    finally:
        subprocess.run(["docker", "volume", "rm", volume], check=True, capture_output=True)


def test_dockerignore_excludes_secrets_editor_backups():
    patterns = set((ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines())
    assert {
        "secrets.env",
        "secrets.env.*",
        "secrets.env~",
        ".secrets.env.swp",
        ".secrets.env.swo",
        "**/#secrets.env#",
    } <= patterns
    assert "!secrets.env.example" in patterns


def test_cors_allow_methods_include_patch():
    methods = _cors_allow_methods()
    assert "PATCH" in methods


def test_patch_preflight_is_allowed_by_configured_cors_methods():
    async def patched(_request):
        return PlainTextResponse("ok")

    app = Starlette(routes=[Route("/api/document/1", patched, methods=["PATCH"])])
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://client.local"],
        allow_credentials=True,
        allow_methods=_cors_allow_methods(),
        allow_headers=["Content-Type"],
    )

    response = TestClient(app).options(
        "/api/document/1",
        headers={
            "Origin": "http://client.local",
            "Access-Control-Request-Method": "PATCH",
        },
    )

    assert response.status_code == 200


def test_testing_docs_use_project_venv_for_python_validation():
    stale_patterns = [
        "python3 -m pytest",
        "python3 -m py_compile",
        "Focused `pytest`",
        "`pytest` on neighboring",
        ".venv/bin/python",
    ]
    for path in TEST_DOCS:
        text = path.read_text(encoding="utf-8")
        for stale in stale_patterns:
            assert stale not in text, f"{path.name} still contains {stale!r}"


# Top-level $HOME entries the Cookbook runners only probe (venv activation
# candidates); the runners never create them.
COOKBOOK_HOME_READ_ONLY = frozenset({"venv", ".venv", "vllm-env"})
HOME_ROOT_RE = re.compile(r"(?:~|\$HOME|\$\{HOME\})/([A-Za-z0-9_.-]+)")


def _dockerfile_service_owned_dirs() -> set[str]:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    match = re.search(r"install -d -o 1000 -g 1000 ([^\\&\n]+)", dockerfile)
    assert match, "Dockerfile no longer pre-creates service-owned /app directories"
    return set(match.group(1).split())


def test_image_precreates_every_home_root_written_by_cookbook_runners():
    """Every $HOME root a Cookbook runner writes must be writable in the image.

    The image keeps /app (HOME) root-owned, so a runner writing to a missing
    top-level entry such as ~/bin, ~/llama.cpp or ~/.config fails with EACCES
    as the service user. This is a source/Dockerfile check on purpose: the
    image cannot be built in the unit suite, and the runner scripts are
    generated text whose $HOME roots are only visible in the source.
    """
    sources = [ROOT / "routes" / "cookbook_helpers.py", ROOT / "routes" / "cookbook_routes.py"]
    roots = set()
    for path in sources:
        roots |= set(HOME_ROOT_RE.findall(path.read_text(encoding="utf-8")))
    written = roots - COOKBOOK_HOME_READ_ONLY
    assert {"bin", "llama.cpp", ".config"} <= written

    service_owned = _dockerfile_service_owned_dirs()
    repair = _load_repair_ownership_module()
    aligned = set(repair.IMAGE_DIRS) | set(repair.VOLUME_DIRS)

    assert sorted(written - service_owned) == []
    assert sorted(written - aligned) == []


def test_a_shared_folder_opens_by_its_own_path_and_is_where_chats_start():
    env = yaml.safe_load(HOST_WORKSPACE_OVERLAY.read_text(encoding="utf-8"))["services"]["odysseus"]["environment"]
    values = dict(entry.split("=", 1) for entry in env)
    assert values["ODYSSEUS_WORKSPACE_HOST_ROOT"] == "${ODYSSEUS_HOST_WORKSPACE_DIR:?set ODYSSEUS_HOST_WORKSPACE_DIR}"
    assert values["ODYSSEUS_WORKSPACE_CONTAINER_ROOT"] in values["ODYSSEUS_WORKSPACE_DEFAULT"]
