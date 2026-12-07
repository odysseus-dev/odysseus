"""Security and offline qualification tests for S1-IC2 native BasicSR patched wheel delivery."""

import hashlib
import io
import json
import tarfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from src import realesrgan_wheel_builder as builder
from tests.test_realesrgan_wheel_security import (
    EXPECTED_PATCHED_DIST_UTIL_SHA256,
    EXPECTED_PATCHED_OPTIONS_SHA256,
    EXPECTED_SDIST_SPECS,
    ORIG_DIST_UTIL,
    ORIG_OPTIONS,
)


def _make_tar_gz(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _synthetic_setup_py(pkg_name: str, version: str) -> bytes:
    return (
        "from setuptools import setup\n"
        f"version_file = '{pkg_name}/version.py'\n"
        "def get_version():\n"
        "    with open(version_file, 'r') as f:\n"
        "        exec(compile(f.read(), version_file, 'exec'))\n"
        "    return locals()['__version__']\n"
        f"setup(name='{pkg_name}', version=get_version(), packages=['{pkg_name}'])\n"
    ).encode("utf-8")


def test_pinned_specs_and_digests_match_docker_wheel_builder():
    builder_map = {f"{n}-{v}.tar.gz": (n, v, sha) for n, v, sha in builder.SDIST_SPECS}
    assert builder_map == EXPECTED_SDIST_SPECS
    assert builder.EXPECTED_PATCHED_DIST_UTIL_SHA256 == EXPECTED_PATCHED_DIST_UTIL_SHA256
    assert builder.EXPECTED_PATCHED_OPTIONS_SHA256 == EXPECTED_PATCHED_OPTIONS_SHA256


def test_detect_and_rewrite_local_basicsr_pip_commands():
    assert builder.detect_basicsr_family_targets("python3 -m pip install --user realesrgan") == ["realesrgan"]
    assert builder.detect_basicsr_family_targets("python3 -m pip install -U gfpgan==1.3.8 basicsr") == [
        "gfpgan",
        "basicsr",
    ]
    assert builder.detect_basicsr_family_targets("python3 -m pip install diffusers transformers") == []

    rewritten = builder.build_local_install_command(
        "python3 -m pip install -U --user --break-system-packages realesrgan",
        targets=["realesrgan"],
        python_exe="/usr/bin/python3",
    )
    assert "realesrgan_wheel_builder.py" in rewritten
    assert "--target realesrgan" in rewritten
    assert "--user" in rewritten
    assert "--break-system-packages" in rewritten
    assert "-m pip install" not in rewritten


def test_offline_sdist_sha256_mismatch_fails_closed(tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    bad_tar = _make_tar_gz({"basicsr-1.4.2/README.md": b"tampered"})
    (cache / "basicsr-1.4.2.tar.gz").write_bytes(bad_tar)
    (cache / "gfpgan-1.3.8.tar.gz").write_bytes(bad_tar)
    (cache / "facexlib-0.3.0.tar.gz").write_bytes(bad_tar)

    out_dir = tmp_path / "wheels"
    with pytest.raises(builder.BasicSRSecurityError, match="SHA-256 mismatch"):
        builder.build_patched_wheels(out_dir, sdist_cache_dir=cache)
    assert list(out_dir.glob("*.whl")) == []


def test_non_https_and_untrusted_hosts_rejected():
    with pytest.raises(builder.BasicSRSecurityError, match="non-HTTPS"):
        builder._validate_https_download_url("http://pypi.org/pypi/basicsr/1.4.2/json")
    with pytest.raises(builder.BasicSRSecurityError, match="untrusted host"):
        builder._validate_https_download_url("https://evil.example.com/basicsr-1.4.2.tar.gz")


def test_safe_extract_rejects_traversal_and_symlinks(tmp_path):
    trav_tar = tmp_path / "trav.tar.gz"
    trav_tar.write_bytes(_make_tar_gz({"../escape.txt": b"boom"}))
    with pytest.raises(builder.BasicSRSecurityError, match="path traversal"):
        builder._safe_extract_tar_gz(trav_tar, tmp_path / "dest1")

    sym_tar = tmp_path / "sym.tar.gz"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo(name="basicsr-1.4.2/link")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        tf.addfile(info)
    sym_tar.write_bytes(buf.getvalue())
    with pytest.raises(builder.BasicSRSecurityError, match="unsafe tar member"):
        builder._safe_extract_tar_gz(sym_tar, tmp_path / "dest2")


def test_patch_extracted_sources_hardens_basicsr_and_rejects_unpatched(tmp_path):
    work = tmp_path / "work"
    for pkg, ver in (("basicsr", "1.4.2"), ("gfpgan", "1.3.8"), ("facexlib", "0.3.0")):
        root = work / f"{pkg}-{ver}"
        (root / pkg).mkdir(parents=True)
        (root / "setup.py").write_bytes(_synthetic_setup_py(pkg, ver))
        (root / pkg / "version.py").write_text(f"__version__ = '{ver}'\n", encoding="utf-8")

    utils = work / "basicsr-1.4.2" / "basicsr" / "utils"
    utils.mkdir(parents=True)
    dist_util = utils / "dist_util.py"
    options_py = utils / "options.py"
    dist_util.write_text(ORIG_DIST_UTIL, encoding="utf-8")
    options_py.write_text(ORIG_OPTIONS, encoding="utf-8")

    # Unpatched files must fail verification
    assert builder._verify_basicsr_files_hardened(dist_util, options_py, require_exact_sha=False) is False

    builder.patch_extracted_sources(work)

    # Patched files must pass structural security verification
    assert builder._verify_basicsr_files_hardened(dist_util, options_py, require_exact_sha=False) is True
    assert "subprocess.getoutput(" not in dist_util.read_text(encoding="utf-8")
    assert "OrderedSafeLoader" in options_py.read_text(encoding="utf-8")
    assert "exec(eval_str)" not in options_py.read_text(encoding="utf-8")


def test_install_realesrgan_family_never_falls_back_to_upstream_basicsr_on_build_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(builder, "verify_installed_basicsr_hardened", lambda py=None: (False, "not installed"))
    ran_cmds: list[list[str]] = []

    def fake_runner(cmd, **kwargs):
        ran_cmds.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    cache = tmp_path / "empty_cache"
    cache.mkdir()
    ok, msg = builder.install_realesrgan_family(
        ["realesrgan"],
        sdist_cache_dir=cache,
        runner=fake_runner,
    )
    assert ok is False
    assert "Refused unsafe upstream BasicSR fallback" in msg
    assert ran_cmds == [], "must never invoke plain pip install when patched wheel build fails"


def test_install_realesrgan_family_uninstalls_if_post_install_verification_fails(monkeypatch):
    # Simulate already_hardened=True initially, then post-install verification detects unpatched basicsr
    states = iter([(True, "initial"), (False, "digest mismatch")])
    monkeypatch.setattr(builder, "verify_installed_basicsr_hardened", lambda py=None: next(states))
    ran_cmds: list[list[str]] = []

    def fake_runner(cmd, **kwargs):
        ran_cmds.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    ok, msg = builder.install_realesrgan_family(["realesrgan"], runner=fake_runner)
    assert ok is False
    assert "Post-install verification failed" in msg
    assert any("uninstall" in cmd and "basicsr" in cmd for cmd in ran_cmds)


def _make_admin_client(tmp_path: Path, router):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from core.auth import AuthManager

    mgr = AuthManager(str(tmp_path / "auth.json"))
    mgr.setup("admin", "AdminPass12345!")

    app = FastAPI()
    app.state.auth_manager = mgr

    @app.middleware("http")
    async def inject_admin(request, call_next):
        request.state.current_user = "admin"
        request.state.api_token = False
        return await call_next(request)

    app.include_router(router)
    return TestClient(app)


def test_shell_route_install_package_uses_patched_builder_for_realesrgan(tmp_path, monkeypatch):
    from routes.shell_routes import setup_shell_routes

    captured_cmds: list[tuple] = []

    class FakeProc:
        returncode = 1

        async def communicate(self):
            return b"", b"Refused unsafe upstream BasicSR fallback"

    async def fake_exec(*cmd, **kwargs):
        captured_cmds.append(cmd)
        return FakeProc()

    monkeypatch.setattr("routes.shell_routes.asyncio.create_subprocess_exec", fake_exec)
    client = _make_admin_client(tmp_path, setup_shell_routes())
    resp = client.post(
        "/api/cookbook/packages/install",
        json={"pip": "realesrgan"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is False
    assert "BasicSR" in body["error"]
    assert len(captured_cmds) == 1
    assert "realesrgan_wheel_builder.py" in captured_cmds[0][1]
    assert "-m" not in captured_cmds[0]


def test_cookbook_serve_route_blocks_remote_plain_realesrgan_pip_install(tmp_path):
    from routes.cookbook_routes import setup_cookbook_routes

    client = _make_admin_client(tmp_path, setup_cookbook_routes())
    resp = client.post(
        "/api/model/serve",
        json={
            "repo_id": "realesrgan",
            "cmd": "python3 -m pip install realesrgan",
            "remote_host": "gpu-box.local",
        },
    )
    assert resp.status_code == 400
    assert "CVE-2024-27763" in resp.json()["detail"]
