"""Which packages Cookbook says are installed, here and on another server.

The packages are small stand-ins on the Python path. The other server is a
shell on this machine in place of SSH, so the real check runs in both cases.
"""
import json
import os
import re
import sys
from pathlib import Path

import pytest

from routes import shell_routes
from routes.cookbook import package_status
from routes.cookbook.package_probe import PACKAGES, probe

LOGIN_SHELL = Path(__file__).parent / "helpers/login_shell.py"


@pytest.fixture
def packages(tmp_path, monkeypatch):
    """Install stand-ins with ``install(module, code, dist)`` and ask with ``ask()``."""
    folder = tmp_path / "site"
    folder.mkdir()
    monkeypatch.setenv("PYTHONPATH", str(folder))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(shell_routes, "_require_admin", lambda request: None)
    monkeypatch.setattr(shell_routes, "_reject_cross_site", lambda request: None)
    monkeypatch.setattr(shell_routes, "_ssh_base_argv", lambda host, port: [sys.executable, str(LOGIN_SHELL)])
    monkeypatch.setattr(shell_routes, "_PACKAGE_STATUS_CACHE", {})
    monkeypatch.setattr(package_status, "_loaded", {})
    endpoint = next(route.endpoint for route in shell_routes.setup_shell_routes().routes
                    if route.path == "/api/cookbook/packages")

    class Packages:
        marks = tmp_path / "imported"

        def install(self, name, code="", dist=None, version="1.0"):
            (folder / f"{name}.py").write_text(
                f"open({str(self.marks)!r}, 'a').write({name + ' '!r})\n{code}\n")
            info = folder / f"{(dist or name).replace('-', '_')}-{version}.dist-info"
            info.mkdir(exist_ok=True)
            (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {dist or name}\nVersion: {version}\n")

        def imported(self):
            return self.marks.read_text().split() if self.marks.exists() else []

        async def ask(self, **query):
            shell_routes._PACKAGE_STATUS_CACHE.clear()
            answer = await endpoint(object(), **query)
            return {row["name"]: row for row in answer["packages"]}

    return Packages()


@pytest.mark.asyncio
async def test_bundles_are_found_by_what_they_install(packages):
    before = await packages.ask()
    assert not any(before[name]["installed"] for name in ("office_docs", "sam_mask", "diffusers"))
    packages.install("markitdown")
    for name in ("transformers", "torch", "diffusers"):
        packages.install(name)
    after = await packages.ask()
    assert all(after[name]["installed"] for name in ("office_docs", "sam_mask", "diffusers", "transformers"))
    assert after["office_docs"]["status_note"] == "Office document extraction: markitdown 1.0"


@pytest.mark.asyncio
async def test_packages_are_never_imported_into_the_server(packages):
    packages.install("transformers")
    packages.install("torch")
    rows = await packages.ask(only="sam_mask")
    assert list(rows) == ["sam_mask"] and rows["sam_mask"]["installed"] is True
    assert packages.imported() == ["transformers", "torch"]
    assert not {"transformers", "torch"} & {name for name, module in sys.modules.items()
                                             if str(getattr(module, "__file__", "")).startswith(os.environ["PYTHONPATH"])}


@pytest.mark.asyncio
@pytest.mark.parametrize("code, reason", [
    ("raise FileNotFoundError('no CUDA folder')", "FileNotFoundError: no CUDA folder"),
    ("raise SystemExit(1)", "SystemExit: 1"),
    ("import os; os._exit(3)", "the import ended the Python process"),
])
async def test_a_package_that_cannot_load_says_why(packages, code, reason):
    packages.install("rembg", code)
    packages.install("transformers")
    rows = await packages.ask()
    assert rows["rembg"]["installed"] is False
    assert rows["rembg"]["status_note"] == f"Installed, but it cannot be loaded: {reason}"
    assert rows["transformers"]["installed"] is True


@pytest.mark.asyncio
async def test_a_working_package_is_loaded_once_per_version(packages):
    packages.install("rembg")
    for _ in range(3):
        assert (await packages.ask(only="rembg"))["rembg"]["installed"] is True
    assert packages.imported() == ["rembg"]
    package_status.forget_local_checks()
    await packages.ask(only="rembg")
    assert packages.imported() == ["rembg", "rembg"]


@pytest.mark.asyncio
async def test_a_failure_is_tried_again(packages):
    packages.install("rembg", "raise ImportError('libGL is missing')")
    assert (await packages.ask(only="rembg"))["rembg"]["installed"] is False
    packages.install("rembg")
    assert (await packages.ask(only="rembg"))["rembg"]["installed"] is True


@pytest.mark.asyncio
async def test_another_server_reports_its_packages(packages, tmp_path):
    commands = tmp_path / "home" / ".local" / "bin"
    commands.mkdir(parents=True)
    (commands / "vllm").write_text("#!/bin/sh\n")
    (commands / "vllm").chmod(0o755)
    packages.install("vllm", version="0.9.2")
    packages.install("sglang")
    rows = await packages.ask(host="gpu-box")
    assert rows["vllm"]["installed"] is True
    assert "vllm 0.9.2" in rows["vllm"]["status_note"]
    assert rows["sglang"]["installed"] is True
    assert rows["diffusers"]["installed"] is False
    # Nothing is imported there.
    assert packages.imported() == []


@pytest.mark.asyncio
async def test_a_failed_check_does_not_call_packages_missing(packages, monkeypatch):
    monkeypatch.setattr(package_status, "_PROBE", "raise SystemExit('python is broken')")
    rows = await packages.ask(host="gpu-box")
    assert rows["vllm"]["installed"] is None
    assert "python is broken" in rows["vllm"]["probe_error"]
    # A package of this server, checked with the same broken script.
    assert rows["rembg"]["installed"] is None


@pytest.mark.asyncio
async def test_each_package_is_looked_up_under_the_name_pip_uses(packages):
    for row in (await packages.ask()).values():
        named = re.split(r"[\[<>=!~;\s]", row["pip"].strip())[0]
        if row.get("kind") == "system" or not named or "+" in named or "/" in named:
            continue
        known = PACKAGES.get(row["name"], (None, [row["name"], row["name"].replace("_", "-")]))[1]
        assert named in known, row["name"]


def test_a_folder_with_the_same_name_is_not_a_package(tmp_path, monkeypatch):
    (tmp_path / "sglang").mkdir()
    monkeypatch.syspath_prepend(str(tmp_path))
    found = probe("sglang")
    assert found["modules"]["sglang"]["found"] is True
    assert package_status.is_installed("sglang", found) is False


def test_a_report_may_follow_other_output():
    assert package_status.read_report('Welcome {name}\n{"vllm": {"dists": {}}, "x": 1}\nbye') == {"vllm": {"dists": {}}}
    with pytest.raises(ValueError):
        package_status.read_report("Traceback")


def test_the_check_runs_on_older_pythons():
    import ast
    from pathlib import Path
    source = Path(package_status.__file__).with_name("package_probe.py").read_text()
    ast.parse(source, feature_version=(3, 8))
    assert len(package_status.probe_command(["vllm"])) < 32_000
    json.dumps(probe("vllm"))


@pytest.mark.asyncio
async def test_packages_installed_while_running_can_be_used(packages, tmp_path, monkeypatch):
    """The folder of ``pip install --user`` may appear after the server started (#4810)."""
    folder = tmp_path / "user-site"
    monkeypatch.setattr("site.getusersitepackages", lambda: str(folder))
    monkeypatch.setattr(sys, "path", list(sys.path))
    await packages.ask()
    assert str(folder) not in sys.path
    folder.mkdir()
    (folder / "shim.pth").write_text("import sys; sys.ody_shim_ran = True\n")
    try:
        await packages.ask()
        assert str(folder) in sys.path and sys.ody_shim_ran
    finally:
        del sys.ody_shim_ran
