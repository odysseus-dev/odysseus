"""Behavioral regressions for bounded container mount initialization."""

import errno
import importlib.util
import os
import shutil
import subprocess
import sys
import uuid
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
UID = os.getuid() or 1000
GID = os.getgid() or 1000


def load_module(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "docker" / (name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def mount_layout(monkeypatch, tmp_path, relative, *, source="/dedicated",
                 mount_target=None, owner=None, mounted=True):
    """Use real directory descriptors, with only mount IDs and ownership simulated."""
    mod = load_module("repair_ownership")
    app = tmp_path / "app"
    for path in (*mod.IMAGE_DIRS, *mod.VOLUME_DIRS):
        (app / path).mkdir(parents=True, exist_ok=True)
    target = app / relative
    target_inode = target.stat().st_ino
    protected = {p.stat().st_ino for p in (app, app / "services", app / "services/cache")}
    real_open = mod.open_dir

    def open_dir(path, stack, parent=None):
        return real_open(str(tmp_path) if path == "/" and parent is None else path, stack, parent)

    def mount_id(fd):
        return 2 if mounted and os.fstat(fd).st_ino == target_inode else 1

    def fstat(fd):
        real = os.fstat(fd)
        if real.st_ino in protected:
            uid, gid = 0, 0
        elif real.st_ino == target_inode and owner is not None:
            uid, gid = owner
        else:
            uid, gid = UID, GID
        return SimpleNamespace(st_uid=uid, st_gid=gid, st_mode=real.st_mode)

    simulated_os = Mock(wraps=os)
    simulated_os.fstat.side_effect = fstat
    simulated_os.ST_RDONLY = os.ST_RDONLY
    monkeypatch.setattr(mod, "os", simulated_os)
    monkeypatch.setattr(mod, "open_dir", open_dir)
    monkeypatch.setattr(mod, "mount_id", mount_id)
    mounts = {1: ("/", "/")}
    if mounted:
        mounts[2] = (source, mount_target or "/app/" + relative)
    monkeypatch.setattr(mod, "load_mounts", lambda: mounts)
    return mod, target


@pytest.mark.parametrize("relative", [".cache", ".npm", ".config", "bin", "llama.cpp", "services/cache/search"])
def test_dedicated_mount_at_writable_root(monkeypatch, tmp_path, relative):
    mod, _ = mount_layout(monkeypatch, tmp_path, relative)
    with ExitStack() as stack:
        assert mod.plan_repairs(stack, UID, GID) == []


@pytest.mark.parametrize("relative", [".cache", "data"])
def test_foreign_owned_dedicated_mount_is_not_chowned(monkeypatch, tmp_path, relative):
    mod, _ = mount_layout(monkeypatch, tmp_path, relative, owner=(UID + 12345, GID + 12345))
    with ExitStack() as stack:
        assert mod.plan_repairs(stack, UID, GID) == []


@pytest.mark.parametrize("relative", ["services", "services/cache"])
def test_protected_parent_mount_refused(monkeypatch, tmp_path, relative):
    mod, _ = mount_layout(monkeypatch, tmp_path, relative)
    with ExitStack() as stack, pytest.raises(ValueError, match="image-owned parent"):
        mod.plan_repairs(stack, UID, GID)


def test_broad_source_not_repaired(monkeypatch, tmp_path):
    mod, _ = mount_layout(monkeypatch, tmp_path, ".cache", source="/", owner=(0, 0))
    with ExitStack() as stack, pytest.raises(ValueError, match=r"/app/\.cache:"):
        mod.plan_repairs(stack, UID, GID)
    mod.os.fchown.assert_not_called()


def test_unexpected_mount_target_refused(monkeypatch, tmp_path):
    mod, _ = mount_layout(monkeypatch, tmp_path, ".cache", mount_target="/app/.cache/other")
    with ExitStack() as stack, pytest.raises(ValueError, match=r"/app/\.cache:"):
        mod.plan_repairs(stack, UID, GID)
    mod.os.fchown.assert_not_called()


def test_symlink_root_refused(monkeypatch, tmp_path):
    mod, target = mount_layout(monkeypatch, tmp_path, ".config", mounted=False)
    target.rmdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    target.symlink_to(outside, target_is_directory=True)
    with ExitStack() as stack, pytest.raises(ValueError):
        mod.plan_repairs(stack, UID, GID)
    assert list(outside.iterdir()) == []


def test_nested_huggingface_mount_can_be_aligned_without_walking(monkeypatch, tmp_path):
    mod, target = mount_layout(monkeypatch, tmp_path, ".cache/huggingface", owner=(0, 0))
    (target / "sentinel").write_text("unchanged")
    with ExitStack() as stack:
        plans = mod.plan_repairs(stack, UID, GID)
        assert [plan[0] for plan in plans] == [".cache/huggingface"]
    assert (target / "sentinel").read_text() == "unchanged"


def test_readonly_model_mount_never_chowned(monkeypatch, tmp_path):
    mod, _ = mount_layout(monkeypatch, tmp_path, ".cache/huggingface", owner=(0, 0))
    mod.os.fstatvfs.return_value = SimpleNamespace(f_flag=os.ST_RDONLY)
    with ExitStack() as stack:
        assert mod.plan_repairs(stack, UID, GID) == []
    mod.os.fchown.assert_not_called()


@pytest.mark.parametrize(("mounted", "error", "expected"), [
    (True, errno.EOPNOTSUPP, 0),
    (True, errno.EPERM, 0),
    (True, errno.EIO, 1),
    (False, errno.EOPNOTSUPP, 1),
])
def test_chown_failure_is_deferred_only_for_known_mount_errors(monkeypatch, tmp_path, capsys, mounted, error, expected):
    mod, _ = mount_layout(monkeypatch, tmp_path, "logs", owner=(0, 0), mounted=mounted)
    mod.os.fchown.side_effect = OSError(error, "ownership change failed")
    monkeypatch.setattr(sys, "argv", ["repair-ownership", "--uid", str(UID), "--gid", str(GID)])
    assert mod.main() == expected
    assert mod.os.fchown.call_count == 1
    assert ("requiring service-user" in capsys.readouterr().err) == (expected == 0)


def test_service_probe_creates_reads_and_removes_file(tmp_path):
    mod = load_module("container_setup")
    mod.check_writable_directory(tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_service_probe_refuses_symlink(tmp_path):
    mod = load_module("container_setup")
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    with pytest.raises(mod.StartupError):
        mod.check_writable_directory(link)
    assert list(real.iterdir()) == []


@pytest.mark.skipif(os.getuid() == 0, reason="requires actual non-root filesystem access")
def test_service_probe_refuses_unwritable_directory(tmp_path):
    mod = load_module("container_setup")
    directory = tmp_path / "read-only"
    directory.mkdir(mode=0o500)
    try:
        with pytest.raises(mod.StartupError, match="service UID/GID"):
            mod.check_writable_directory(directory)
        assert list(directory.iterdir()) == []
    finally:
        directory.chmod(0o700)


@pytest.mark.skipif(os.getuid() == 0 or os.getgid() == 0, reason="requires actual non-root service identity")
def test_unwritable_dedicated_root_stops_before_backend_setup(monkeypatch, tmp_path):
    mod = load_module("container_setup")
    for path in (*load_module("repair_ownership").IMAGE_DIRS, "data", "logs", ".ssh", ".local"):
        (tmp_path / path).mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(mod, "APP", tmp_path)
    monkeypatch.setenv("ODYSSEUS_SKIP_ADMIN_PROMPT", "1")
    setup = Mock()
    monkeypatch.setitem(sys.modules, "setup", setup)
    blocked = tmp_path / ".config"
    blocked.chmod(0o500)
    try:
        with pytest.raises(mod.StartupError, match="service UID/GID"):
            mod.main()
        setup.setup_container.assert_not_called()
    finally:
        blocked.chmod(0o700)


def test_gpu_cache_defaults_created_without_writable_home(monkeypatch, tmp_path):
    mod = load_module("container_setup")
    (tmp_path / ".cache").mkdir()
    monkeypatch.setattr(mod, "APP", tmp_path)
    monkeypatch.setenv("CUDA_CACHE_PATH", str(tmp_path / ".cache/cuda"))
    monkeypatch.setenv("TRITON_CACHE_DIR", str(tmp_path / ".cache/triton"))
    tmp_path.chmod(0o500)
    try:
        mod.initialize_gpu_caches()
        assert {p.name for p in (tmp_path / ".cache").iterdir()} == {"cuda", "triton"}
        assert not (tmp_path / ".nv").exists()
        assert not (tmp_path / ".triton").exists()
    finally:
        tmp_path.chmod(0o700)


def test_gpu_cache_custom_path_not_created(monkeypatch, tmp_path):
    mod = load_module("container_setup")
    (tmp_path / ".cache").mkdir()
    monkeypatch.setattr(mod, "APP", tmp_path)
    monkeypatch.setenv("CUDA_CACHE_PATH", str(tmp_path / "other"))
    monkeypatch.delenv("TRITON_CACHE_DIR", raising=False)
    mod.initialize_gpu_caches()
    assert not (tmp_path / "other").exists()
    assert list((tmp_path / ".cache").iterdir()) == []


def test_image_declares_gpu_cache_defaults_under_writable_root():
    # Build/runtime qualification remains separate from this image contract.
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert "CUDA_CACHE_PATH=/app/.cache/cuda" in dockerfile
    assert "TRITON_HOME=/app/.cache" in dockerfile
    assert "TRITON_CACHE_DIR=/app/.cache/triton" in dockerfile


@pytest.mark.skipif(shutil.which("docker") is None, reason="Docker CLI is unavailable")
def test_real_entrypoint_dedicated_cache_and_config_mounts():
    """Requires the exact candidate image, built on an isolated Docker host."""
    image = os.environ.get("ODYSSEUS_DOCKER_TEST_IMAGE", "odysseus-odysseus:latest")
    if subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode:
        pytest.skip("candidate Docker image is unavailable")
    volumes = []
    try:
        for _ in range(2):
            name = "odysseus-mount-compat-" + uuid.uuid4().hex
            subprocess.run(["docker", "volume", "create", name], check=True, capture_output=True)
            volumes.append(name)
            subprocess.run(
                ["docker", "run", "--rm", "--pull=never", "--network", "none",
                 "--entrypoint", "sh", "-v", f"{name}:/fixture", image,
                 "-ec", "chown 0:0 /fixture; chmod 0755 /fixture"],
                check=True, capture_output=True, timeout=60,
            )
        result = subprocess.run(
            ["docker", "run", "--rm", "--pull=never", "--network", "none",
             "-v", f"{volumes[0]}:/app/.cache", "-v", f"{volumes[1]}:/app/.config",
             "-e", "PUID=23456", "-e", "PGID=23456",
             "-e", "ODYSSEUS_ADMIN_PASSWORD=acceptance-fixture-only", image,
             "sh", "-ec",
             'test "$(id -u):$(id -g)" = 23456:23456; test ! -w "$HOME"; '
             'test "$CUDA_CACHE_PATH" = /app/.cache/cuda; '
             'test "$TRITON_CACHE_DIR" = /app/.cache/triton; '
             'test "$TRITON_HOME" = /app/.cache; '
             'for dir in "$CUDA_CACHE_PATH" "$TRITON_CACHE_DIR" "$HOME/.config"; do '
             'printf probe > "$dir/probe"; test "$(cat "$dir/probe")" = probe; rm "$dir/probe"; done'],
            capture_output=True, text=True, timeout=120,
        )
        assert result.returncode == 0, "candidate entrypoint or cache I/O failed"
    finally:
        for name in volumes:
            subprocess.run(["docker", "volume", "rm", name], capture_output=True, check=True, timeout=60)
