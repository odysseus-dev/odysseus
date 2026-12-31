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


def _synthetic_setup_py(pkg_name: str, version: str, packages: list[str] | None = None) -> bytes:
    pkg_list = packages or [pkg_name]
    return (
        "from setuptools import setup\n"
        f"version_file = '{pkg_name}/version.py'\n"
        "def get_version():\n"
        "    with open(version_file, 'r') as f:\n"
        "        exec(compile(f.read(), version_file, 'exec'))\n"
        "    return locals()['__version__']\n"
        f"setup(name='{pkg_name}', version=get_version(), packages={pkg_list!r})\n"
    ).encode("utf-8")


def test_pinned_specs_and_digests_match_docker_wheel_builder():
    builder_map = {f"{n}-{v}.tar.gz": (n, v, sha) for n, v, sha in builder.SDIST_SPECS}
    assert builder_map == EXPECTED_SDIST_SPECS
    assert builder.EXPECTED_PATCHED_DIST_UTIL_SHA256 == EXPECTED_PATCHED_DIST_UTIL_SHA256
    assert builder.EXPECTED_PATCHED_OPTIONS_SHA256 == EXPECTED_PATCHED_OPTIONS_SHA256


def test_detect_and_rewrite_local_basicsr_pip_commands():
    assert list(builder.inspect_pip_install_basicsr_policy("python3 -m pip install --user realesrgan").targets) == ["realesrgan"]
    assert list(builder.inspect_pip_install_basicsr_policy("python3 -m pip install -U gfpgan==1.3.8 basicsr").targets) == [
        "gfpgan",
        "basicsr",
    ]
    assert list(builder.inspect_pip_install_basicsr_policy("python3 -m pip install diffusers transformers").targets) == []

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
    for cmd in (
        "python3 -m pip install realesrgan",
        "python3 -m pip --no-cache-dir install realesrgan",
        "python3 -u -m pip -q --timeout 30 install BasicSR==1.4.2",
        "uv pip install realesrgan",
    ):
        resp = client.post(
            "/api/model/serve",
            json={
                "repo_id": "realesrgan",
                "cmd": cmd,
                "remote_host": "gpu-box.local",
            },
        )
        assert resp.status_code == 400, f"expected 400 for {cmd}, got {resp.status_code}"
        assert "CVE-2024-27763" in resp.json()["detail"]


@pytest.mark.parametrize(
    "cmd,expected_targets",
    [
        ("python3 -m pip --no-cache-dir install realesrgan", ["realesrgan"]),
        ("python3 -u -m pip -q --isolated install realesrgan", ["realesrgan"]),
        ("python3 -um pip --timeout 30 install BasicSR==1.4.2", ["basicsr"]),
        ("PIP_NO_CACHE_DIR=1 /usr/bin/python3 -m pip --no-cache-dir install gfpgan", ["gfpgan"]),
        ("pip3 install realesrgan", ["realesrgan"]),
        ("uv pip install realesrgan", ["realesrgan"]),
        ("pip install -e basicsr", ["basicsr"]),
        ("pip install --editable=basicsr", ["basicsr"]),
        ("pip install -ebasicsr", ["basicsr"]),
        ("pip install -e git+https://github.com/XPixelGroup/BasicSR.git", ["basicsr"]),
        ("pip install --editable git+https://github.com/XPixelGroup/BasicSR.git#egg=basicsr", ["basicsr"]),
        ("pip install -e ./BasicSR", ["basicsr"]),
        ("pip install basicsr @ git+https://github.com/XPixelGroup/BasicSR.git", ["basicsr"]),
        ("pip install https://files.pythonhosted.org/packages/a/b/basicsr-1.4.2.tar.gz", ["basicsr"]),
    ],
)
def test_detect_basicsr_across_pip_invocation_and_editable_variants(cmd, expected_targets):
    """BLOCKER-6 regression: pip global flags, uv pip, pip3, editable, and VCS/URL
    forms must all be detected."""
    assert builder.is_pip_install_command(cmd) is True
    assert list(builder.inspect_pip_install_basicsr_policy(cmd).targets) == expected_targets


@pytest.mark.parametrize(
    "cmd,repo_id",
    [
        ("python3 -m pip install -e basicsr", "basicsr"),
        ("python3 -m pip install --editable=basicsr", "basicsr"),
        ("python3 -m pip install -e git+https://github.com/XPixelGroup/BasicSR.git", "basicsr"),
        ("python3 -m pip --no-cache-dir install -e ./BasicSR", "basicsr"),
        ("python3 -m pip install basicsr @ git+https://github.com/XPixelGroup/BasicSR.git", "basicsr"),
        ("python3 -m pip install https://files.pythonhosted.org/packages/x/basicsr-1.4.2.tar.gz", "basicsr"),
        ("python3 -m pip --no-cache-dir install --index-url https://evil.example/simple realesrgan", "realesrgan"),
        ("python3 -m pip install --no-deps realesrgan", "realesrgan"),
        ("python3 -m pip install realesrgan pillow", "realesrgan"),
        ("python3 -m pip install -r /tmp/requirements.txt", "realesrgan"),
        ("python3 -m pip --no-cache-dir install --requirement=/tmp/requirements.txt", "vllm"),
    ],
)
def test_cookbook_serve_route_fails_closed_on_unsafe_or_editable_basicsr_forms(tmp_path, cmd, repo_id):
    """BLOCKER-6 regression: editable, VCS, direct URL, requirements-file, mixed,
    and custom-index BasicSR installs must fail closed with actionable guidance."""
    from routes.cookbook_routes import setup_cookbook_routes

    client = _make_admin_client(tmp_path, setup_cookbook_routes())
    resp = client.post(
        "/api/model/serve",
        json={"repo_id": repo_id, "cmd": cmd},
    )
    assert resp.status_code == 400, f"expected 400 for {cmd}, got {resp.status_code}: {resp.text}"
    detail = resp.json()["detail"]
    assert "CVE-2024-27763" in detail
    assert "realesrgan_wheel_builder" in detail


def test_cookbook_serve_route_preserves_legitimate_non_basicsr_pip_with_global_flags():
    """Legitimate non-BasicSR pip installs with global options remain supported."""
    insp = builder.inspect_pip_install_basicsr_policy(
        "python3 -m pip --no-cache-dir install -U vllm"
    )
    assert insp.is_pip_install is True
    assert insp.targets == ()
    assert insp.unsupported_reasons == ()
    assert insp.uses_requirement_file is False


@pytest.mark.parametrize(
    "cmd,requirement,constraint",
    [
        ("python3 -m pip install -Ur r.txt", True, False),
        ("python3 -m pip install -qr r.txt", True, False),
        ("python3 -m pip install -UIr r.txt", True, False),
        ("python3 -m pip install -Uqrr.txt", True, False),
        ("uv pip install -Ur r.txt", True, False),
        ("python3 -m pip install --requirements-from-script s.py", True, False),
        ("python3 -m pip install --requirements-f=s.py", True, False),
        ("python3 -m pip install --requirem r.txt", True, False),
        ("python3 -m pip install -Uc c.txt vllm", False, True),
        ("python3 -m pip install --const c.txt vllm", False, True),
    ],
)
def test_pip_short_option_clusters_and_long_abbreviations_detect_requirement_files(
    cmd, requirement, constraint
):
    """S1 review finding 12: pip (optparse) and uv (clap) accept short-option
    clusters such as ``-Ur r.txt`` and pip accepts unique long-option prefixes,
    so ``-r``/``-c`` must be found anywhere in a cluster or by prefix."""
    insp = builder.inspect_pip_install_basicsr_policy(cmd)
    assert insp.is_pip_install is True
    assert insp.uses_requirement_file is requirement
    assert insp.uses_constraint_file is constraint
    assert "r.txt" not in insp.other_targets
    assert "c.txt" not in insp.other_targets


@pytest.mark.parametrize(
    "cmd,targets,editable,unsafe,other",
    [
        ("pip install -Ue ./BasicSR", ["basicsr"], ["basicsr"], [], []),
        ("pip install -qebasicsr", ["basicsr"], ["basicsr"], [], []),
        ("pip install --edi=basicsr", ["basicsr"], ["basicsr"], [], []),
        ("pip install -UI realesrgan", ["realesrgan"], [], ["-I"], []),
        ("pip install -Ui https://evil.example/simple realesrgan", ["realesrgan"], [], ["-i"], []),
        ("pip install -qt /opt/x realesrgan", ["realesrgan"], [], ["-t"], []),
        ("pip install -qU vllm", [], [], [], ["vllm"]),
    ],
)
def test_pip_short_option_clusters_attribute_values_to_the_right_option(
    cmd, targets, editable, unsafe, other
):
    """Value-taking letters inside a cluster consume the rest of the cluster or
    the next token; flag letters before them are still seen."""
    insp = builder.inspect_pip_install_basicsr_policy(cmd)
    assert list(insp.targets) == targets
    assert list(insp.editable_targets) == editable
    assert list(insp.unsafe_flags) == unsafe
    assert list(insp.other_targets) == other
    assert insp.uses_requirement_file is False


@pytest.mark.parametrize(
    "cmd",
    [
        "python3 -m pip install -Ur /tmp/requirements.txt",
        "python3 -m pip install -qr /tmp/requirements.txt",
        "python3 -m pip install --requirements-from-script /tmp/script.py",
    ],
)
def test_cookbook_serve_route_blocks_clustered_requirement_file_flags(tmp_path, monkeypatch, cmd):
    """S1 review finding 12: the serve route's requirements-file ban must hold
    for clustered short options, not only a bare ``-r``."""
    import routes.cookbook_routes as cookbook_routes
    from routes.cookbook_routes import setup_cookbook_routes

    async def _no_binary(*_args, **_kwargs):
        return False

    # A regression must not launch a real tmux serve session from the test.
    monkeypatch.setattr(cookbook_routes, "_binary_available", _no_binary)
    client = _make_admin_client(tmp_path, setup_cookbook_routes())
    resp = client.post("/api/model/serve", json={"repo_id": "vllm", "cmd": cmd})
    assert resp.status_code == 400, f"expected 400 for {cmd}, got {resp.status_code}: {resp.text}"
    assert "requirements files" in resp.json()["detail"]


def test_isolated_patched_wheel_build_and_install_verifies_installed_source_content(tmp_path, monkeypatch):
    """BLOCKER-6 qualification: build patched wheel from offline sdist, install
    into an isolated directory, and verify actual installed dist_util.py and
    options.py source content (not merely the package version)."""
    import os
    import shutil
    import subprocess
    import sys

    wheelhouse = os.environ.get("TEST_WHEELHOUSE")
    if not wheelhouse:
        pytest.skip("Offline build backends require TEST_WHEELHOUSE")
    assert Path(wheelhouse).is_dir(), "TEST_WHEELHOUSE must point to the prepared wheel directory"
    monkeypatch.setenv("PIP_CONFIG_FILE", os.devnull)
    monkeypatch.setenv("PIP_NO_INDEX", "1")
    monkeypatch.setenv("PIP_FIND_LINKS", wheelhouse)

    pip_python = None
    for candidate in (sys.executable, shutil.which("python3"), shutil.which("python")):
        if not candidate:
            continue
        probe = subprocess.run(
            [candidate, "-m", "pip", "--version"],
            capture_output=True,
            text=True,
            check=False,
        )
        if probe.returncode == 0:
            pip_python = candidate
            break
    if pip_python is None:
        pytest.skip("no Python interpreter with pip available")

    sdist_cache = tmp_path / "sdist_cache"
    sdist_cache.mkdir()
    wheel_out = tmp_path / "wheels"
    install_target = tmp_path / "site_packages"
    install_target.mkdir()

    specs = []
    for pkg, ver in (("basicsr", "1.4.2"), ("gfpgan", "1.3.8"), ("facexlib", "0.3.0")):
        pkgs = ["basicsr", "basicsr.utils"] if pkg == "basicsr" else [pkg]
        files = {
            f"{pkg}-{ver}/setup.py": _synthetic_setup_py(pkg, ver, packages=pkgs),
            f"{pkg}-{ver}/{pkg}/__init__.py": f"__version__ = '{ver}'\n".encode("utf-8"),
            f"{pkg}-{ver}/{pkg}/version.py": f"__version__ = '{ver}'\n".encode("utf-8"),
        }
        if pkg == "basicsr":
            files[f"{pkg}-{ver}/basicsr/utils/__init__.py"] = b""
            files[f"{pkg}-{ver}/basicsr/utils/dist_util.py"] = ORIG_DIST_UTIL.encode("utf-8")
            files[f"{pkg}-{ver}/basicsr/utils/options.py"] = ORIG_OPTIONS.encode("utf-8")
        tar_bytes = _make_tar_gz(files)
        (sdist_cache / f"{pkg}-{ver}.tar.gz").write_bytes(tar_bytes)
        specs.append((pkg, ver, hashlib.sha256(tar_bytes).hexdigest()))

    monkeypatch.setattr(builder, "SDIST_SPECS", tuple(specs))
    # For synthetic test sdists (stripped headers vs upstream PyPI files), verify
    # patched structural security checks while running the real wheel build + pip install.
    real_verify = builder._verify_basicsr_files_hardened
    monkeypatch.setattr(
        builder,
        "_verify_basicsr_files_hardened",
        lambda du, op, *, require_exact_sha=True: real_verify(du, op, require_exact_sha=False),
    )

    wheels = builder.build_patched_wheels(wheel_out, python_exe=pip_python, sdist_cache_dir=sdist_cache)
    assert len(wheels) == 3

    proc = subprocess.run(
        [
            pip_python,
            "-m",
            "pip",
            "install",
            "--no-cache-dir",
            "--no-deps",
            "--no-index",
            "--find-links",
            str(wheel_out),
            "--target",
            str(install_target),
            *(str(w) for w in wheels),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"isolated wheel install failed: {proc.stderr}"

    installed_dist = install_target / "basicsr" / "utils" / "dist_util.py"
    installed_opts = install_target / "basicsr" / "utils" / "options.py"
    assert installed_dist.is_file()
    assert installed_opts.is_file()
    assert real_verify(installed_dist, installed_opts, require_exact_sha=False) is True
    dist_src = installed_dist.read_text(encoding="utf-8")
    opts_src = installed_opts.read_text(encoding="utf-8")
    assert "subprocess.getoutput(" not in dist_src
    assert "timeout=10" in dist_src
    assert "OrderedSafeLoader" in opts_src
    assert "ast.literal_eval" in opts_src
    assert "exec(eval_str)" not in opts_src
