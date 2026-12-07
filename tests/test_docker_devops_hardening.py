"""Static regressions for Docker/devops hardening contracts."""

import ast
import os
import re
import shutil
import subprocess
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

    assert "HEALTHCHECK " in dockerfile
    assert "/api/health" in dockerfile
    assert "ODYSSEUS_CONTAINER_NETWORK_MODE" in dockerfile
    assert '--noproxy "*"' in dockerfile
    assert "-fsSg" in dockerfile
    assert "http://[::1]:" in dockerfile
    assert 'http://[${host}]:' in dockerfile
    assert "DOCKER_CLI_SHA256_AMD64=" in dockerfile
    assert "DOCKER_CLI_SHA256_ARM64=" in dockerfile
    assert "sha256sum -c /tmp/docker.tgz.sha256" in dockerfile
    assert "chmod 0755 /usr/local/bin/entrypoint.sh /usr/local/bin/repair-ownership.py" in dockerfile
    assert "chmod 0644 /etc/chromium/policies/managed/odysseus-emudhra.json" in dockerfile


def test_searxng_healthchecks_bypass_proxy_and_validation_dockerfile_avoids_misleading_user():
    searxng_df = (ROOT / "docker" / "searxng" / "Dockerfile").read_text(encoding="utf-8")
    assert "ProxyHandler({})" in searxng_df
    assert "http://127.0.0.1:8080/healthz" in searxng_df
    assert "USER searxng" not in searxng_df

    for path in COMPOSE_FILES:
        compose = yaml.safe_load(path.read_text(encoding="utf-8"))
        hc = compose["services"]["searxng"]["healthcheck"]["test"]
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
    assert '"$PYTHON_BIN" /app/setup.py || true' in script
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
    path_export = script.index('export PATH="/app/.local/bin:$PATH"')
    gosu_capture = script.index('GOSU_BIN="$(command -v gosu)"')
    python_capture = script.index('PYTHON_BIN="$(command -v python)"')
    repair_call = script.index('"$PYTHON_BIN" /usr/local/bin/repair-ownership.py')
    setup_call = script.index('"$GOSU_BIN" "$ODY_USER" "$PYTHON_BIN" /app/setup.py')
    final_exec = script.index('exec "$GOSU_BIN" "$ODY_USER" "$@"')

    assert gosu_capture < repair_call < path_export < setup_call
    assert python_capture < repair_call < path_export < setup_call
    assert final_exec > path_export


def test_docker_entrypoint_ownership_repair_stays_inside_expected_mounts():
    helper = (ROOT / "docker" / "repair_ownership.py").read_text(encoding="utf-8")
    assert "O_NOFOLLOW" in helper
    assert "follow_symlinks=False" in helper
    for path in ("/app/data", "/app/logs", "/app/.ssh", "/app/.cache", "/app/.local"):
        assert f'"{path}"' in helper
    assert "parse_mountinfo" in helper
    assert "is_broad_mount_root" in helper
    assert "Skipping recursive ownership repair" in helper
    assert "st.st_uid != uid or st.st_gid != gid" in helper


def test_docker_entrypoint_repairs_cache_parent_without_recursive_walk():
    """Pin the hard-coded container-path contract without running entrypoint as root."""
    helper = (ROOT / "docker" / "repair_ownership.py").read_text(encoding="utf-8")
    assert '"/app/.cache"' in helper
    assert '"/app/.cache/huggingface"' in helper
    assert "SINGLE_DIR_REPAIRS" in helper
    assert "repair_single_dir" in helper
    app_repair = helper.index('repair_tree(\n        "/app"')
    single_repair = helper.index("for single_dir in SINGLE_DIR_REPAIRS:")
    bind_repair = helper.index("for bind_dir in BIND_MOUNT_REPAIRS:")
    assert app_repair < single_repair < bind_repair


def _load_repair_ownership_module():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "odysseus_repair_ownership", ROOT / "docker" / "repair_ownership.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_repair_ownership_helper_rejects_symlink_roots_parents_and_leaf_targets(
    tmp_path, monkeypatch
):
    mod = _load_repair_ownership_module()
    target_dir = tmp_path / "outside_dir"
    target_dir.mkdir()
    target_file = target_dir / "secret.txt"
    target_file.write_text("root-data", encoding="utf-8")

    # 1. Symlinked repair root must be refused.
    sym_root = tmp_path / "sym_root"
    sym_root.symlink_to(target_dir)
    assert mod.open_dir_nofollow(str(sym_root)) is None
    assert mod.repair_single_dir(str(sym_root), 1000, 1000) is False

    # 2. Symlinked parent directory must be refused.
    sym_parent = tmp_path / "sym_parent"
    sym_parent.symlink_to(target_dir)
    nested_in_target = target_dir / "child"
    nested_in_target.mkdir()
    assert mod.open_dir_nofollow(str(sym_parent / "child")) is None
    assert mod.repair_single_dir(str(sym_parent / "child"), 1000, 1000) is False

    # 3. Tree repair must not descend into symlinked subdirs or dereference leaf symlinks.
    tree = tmp_path / "data"
    tree.mkdir()
    real_file = tree / "app.db"
    real_file.write_text("db", encoding="utf-8")
    (tree / "escape_dir").symlink_to(target_dir)
    (tree / "escape_file").symlink_to(target_file)

    fchown_calls: list[tuple[int, int, int]] = []
    chown_calls: list[tuple[str, int, int, bool]] = []
    monkeypatch.setattr(mod.os, "fchown", lambda fd, u, g: fchown_calls.append((fd, u, g)))
    monkeypatch.setattr(
        mod.os,
        "chown",
        lambda name, u, g, *, dir_fd=None, follow_symlinks=True: chown_calls.append(
            (name, u, g, follow_symlinks)
        ),
    )

    assert mod.repair_tree(str(tree), 99999, 99998) is True
    assert all(follow is False for _, _, _, follow in chown_calls)
    repaired_names = {name for name, _, _, _ in chown_calls}
    assert "app.db" in repaired_names
    assert "secret.txt" not in repaired_names


def test_repair_ownership_helper_stops_at_same_fs_bind_mounts_and_broad_roots(
    tmp_path, monkeypatch, capsys
):
    mod = _load_repair_ownership_module()
    root = tmp_path / "data"
    sub_normal = root / "normal"
    sub_mount = root / "nested_bind"
    sub_normal.mkdir(parents=True)
    sub_mount.mkdir(parents=True)
    (sub_normal / "ok.txt").write_text("ok", encoding="utf-8")
    (sub_mount / "keep.txt").write_text("keep", encoding="utf-8")

    chown_names: list[str] = []
    monkeypatch.setattr(mod.os, "fchown", lambda fd, u, g: None)
    monkeypatch.setattr(
        mod.os,
        "chown",
        lambda name, u, g, *, dir_fd=None, follow_symlinks=True: chown_names.append(name),
    )

    mountinfo = (
        f"101 100 8:1 /host/odysseus/data {root} rw - ext4 /dev/sda1 rw\n"
        f"102 101 8:1 /host/other {sub_mount} rw - ext4 /dev/sda1 rw\n"
    )
    mounts = mod.parse_mountinfo(mountinfo)
    assert mod.repair_bind_mount(str(root), 1042, 1042, mounts) is True
    assert "ok.txt" in chown_names
    assert "keep.txt" not in chown_names

    # Broad host mount root (/home) must skip recursive walk.
    chown_names.clear()
    broad_mounts = mod.parse_mountinfo(
        f"103 100 8:1 /home {root} rw - ext4 /dev/sda1 rw\n"
    )
    assert mod.repair_bind_mount(str(root), 1042, 1042, broad_mounts) is True
    assert "ok.txt" not in chown_names
    assert "Skipping recursive ownership repair" in capsys.readouterr().err


def test_repair_ownership_helper_repairs_gid_only_mismatch_and_rejects_zero_ids(
    tmp_path, monkeypatch
):
    mod = _load_repair_ownership_module()
    root = tmp_path / "data"
    root.mkdir()
    sample = root / "marker.txt"
    sample.write_text("x", encoding="utf-8")

    st = sample.stat()
    chown_calls: list[tuple[str, int, int]] = []
    monkeypatch.setattr(mod.os, "fchown", lambda fd, u, g: None)
    monkeypatch.setattr(
        mod.os,
        "chown",
        lambda name, u, g, *, dir_fd=None, follow_symlinks=True: chown_calls.append(
            (name, u, g)
        ),
    )

    # Matching UID, mismatched GID must still trigger chown.
    assert mod.repair_tree(str(root), st.st_uid, st.st_gid + 1) is True
    assert ("marker.txt", st.st_uid, st.st_gid + 1) in chown_calls

    assert mod.main(["--uid", "0", "--gid", "1000"]) == 1
    assert mod.main(["--uid", "1000", "--gid", "0"]) == 1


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
                "--entrypoint", "sh",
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
    """Verify PUID/PGID validation, PGID=100, GID-only repair, and symlink non-dereference."""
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
            "-e", "PUID=1000", "-e", "PGID=100",
            image, "id",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "uid=1000(odysseus) gid=100(users)" in pgid_res.stdout

    # 3. Symlink in /app/data pointing to root-owned file outside /app/data must
    #    not change target ownership, while UID-match/GID-mismatch file is repaired.
    sym_res = subprocess.run(
        [
            "docker", "run", "--rm", "--pull=never",
            "--entrypoint", "sh",
            image, "-c",
            "set -e; "
            "touch /tmp/root_target /app/data/gid_mismatch; "
            "chown 0:0 /tmp/root_target; "
            "chown 1042:1000 /app/data/gid_mismatch; "
            "ln -s /tmp/root_target /app/data/escape_link; "
            "chown -h 0:0 /app/data/escape_link; "
            "PUID=1042 PGID=1042 /usr/local/bin/entrypoint.sh sh -c "
            "'printf \"RESULT target=%s mismatch=%s id=%s\\n\" "
            "\"$(stat -c %u:%g /tmp/root_target)\" "
            "\"$(stat -c %u:%g /app/data/gid_mismatch)\" "
            "\"$(id -u):$(id -g)\"'",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "RESULT target=0:0 mismatch=1042:1042 id=1042:1042" in sym_res.stdout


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
