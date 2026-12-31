"""Unit tests for the orjson / chromadb dependency-graph guard."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.helpers.cli_loader import load_script

guard = load_script("check_no_orjson.py")


class _FakeDist:
    def __init__(self, name: str, version: str, requires=None):
        self.metadata = {"Name": name}
        self.version = version
        self.requires = list(requires or [])


def test_check_installed_accepts_clean_environment(tmp_path):
    (tmp_path / "httpx-0.29.0.dist-info").mkdir()
    dists = [_FakeDist("httpx", "0.29.0"), _FakeDist("fastapi", "0.168.3", ["starlette>=1.0"])]
    errors = guard.check_installed(distributions=dists, site_dirs=[tmp_path], check_imports=False)
    assert errors == []


def test_check_installed_flags_forbidden_dist_transitive_req_and_leftover_files(tmp_path):
    (tmp_path / "orjson-3.13.0.dist-info").mkdir()
    dists = [
        _FakeDist("orjson", "3.13.0"),
        _FakeDist("some-wrapper", "1.0.0", ["orjson>=3.9.12"]),
        _FakeDist("chromadb_client", "1.5.9", ["orjson>=3.9.12"]),
    ]
    errors = guard.check_installed(distributions=dists, site_dirs=[tmp_path], check_imports=False)
    assert any("orjson==3.13.0" in e for e in errors)
    assert any("some-wrapper==1.0.0" in e and "orjson>=3.9.12" in e for e in errors)
    assert any("chromadb_client==1.5.9" in e for e in errors)
    assert any("orjson-3.13.0.dist-info" in e for e in errors)


def test_find_forbidden_in_compiled_output_detects_transitive_orjson():
    compiled = "\n".join([
        "httpx==0.29.0             # via -r requirements.txt",
        "numpy==2.5.5              # via -r requirements.txt",
        "orjson==3.13.0            # via some-transitive-pkg",
        "chromadb-client==1.5.9    # via -r requirements.txt",
    ])
    hits = guard.find_forbidden_in_compiled_output(compiled)
    assert len(hits) == 2
    assert any("orjson==3.13.0" in h for h in hits)
    assert any("chromadb-client==1.5.9" in h for h in hits)


def test_find_forbidden_in_compiled_output_passes_clean_graph():
    compiled = "\n".join([
        "httpx==0.29.0             # via -r requirements.txt",
        "numpy==2.5.5              # via -r requirements.txt",
        "pydantic==2.14.4          # via fastapi",
    ])
    assert guard.find_forbidden_in_compiled_output(compiled) == []


def test_check_resolved_profiles_reports_subprocess_hits(tmp_path, monkeypatch):
    for name in ("requirements.txt", "requirements-dev.txt", "requirements-optional.txt"):
        (tmp_path / name).write_text("httpx\n", encoding="utf-8")

    monkeypatch.setattr(guard.shutil, "which", lambda _cmd: "/usr/bin/uv")

    def fake_run(cmd, **_kwargs):
        return SimpleNamespace(
            returncode=0,
            stdout="httpx==0.29.0\norjson==3.13.0  # via rogue-dep\n",
            stderr="",
        )

    monkeypatch.setattr(guard.subprocess, "run", fake_run)
    violations, exec_errors = guard.check_resolved_profiles_detailed(repo_root=tmp_path, python_versions=("3.14",))
    assert exec_errors == []
    assert len(violations) == 4
    assert all("orjson==3.13.0" in h for h in violations)


def test_main_distinguishes_contamination_exit_3_from_execution_error_exit_2(monkeypatch):
    # Clean -> exit 0
    monkeypatch.setattr(guard, "check_installed", lambda: [])
    assert guard.main(["--installed"]) == guard.EXIT_OK == 0

    # Confirmed contamination -> exit 3
    monkeypatch.setattr(guard, "check_installed", lambda: ["Forbidden installed distribution: orjson==3.13.0"])
    assert guard.main(["--installed"]) == guard.EXIT_CONTAMINATED == 3

    # Unexpected runtime failure -> exit 2 (never 3)
    def boom():
        raise OSError("permission denied reading site-packages")

    monkeypatch.setattr(guard, "check_installed", boom)
    assert guard.main(["--installed"]) == guard.EXIT_ERROR == 2

    # Missing uv during --resolve -> exit 2 (execution error, not contamination)
    monkeypatch.setattr(guard.shutil, "which", lambda _cmd: None)
    assert guard.main(["--resolve"]) == guard.EXIT_ERROR == 2


def test_clean_venv_ignores_disabled_user_site_with_orjson(tmp_path):
    """A clean venv (user site disabled) must exit 0 even if ~/.local has orjson."""
    import os
    import subprocess
    import sys
    import venv

    venv_dir = tmp_path / "clean-venv"
    venv.create(venv_dir, with_pip=False, symlinks=True)
    venv_py = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")

    user_base = tmp_path / "userbase"
    # Determine exact user-site path under PYTHONUSERBASE for this interpreter
    env_enabled = {k: v for k, v in os.environ.items() if k != "PYTHONNOUSERSITE"}
    env_enabled["PYTHONUSERBASE"] = str(user_base)
    user_site = Path(
        subprocess.check_output(
            [sys.executable, "-c", "import site; print(site.getusersitepackages())"],
            env=env_enabled,
            text=True,
        ).strip()
    )
    user_site.mkdir(parents=True, exist_ok=True)
    (user_site / "orjson").mkdir()
    (user_site / "orjson" / "__init__.py").write_text("__version__ = '3.13.0'\n", encoding="utf-8")
    (user_site / "orjson-3.13.0.dist-info").mkdir()
    (user_site / "orjson-3.13.0.dist-info" / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: orjson\nVersion: 3.13.0\n",
        encoding="utf-8",
    )

    guard_script = Path(__file__).resolve().parent.parent / "scripts" / "check_no_orjson.py"

    # 1. Clean venv has ENABLE_USER_SITE=False -> must pass (exit 0)
    res_clean = subprocess.run(
        [str(venv_py), str(guard_script), "--installed"],
        env=env_enabled,
        capture_output=True,
        text=True,
    )
    assert res_clean.returncode == 0, res_clean.stderr

    # 2. A venv with system_site_packages=True has ENABLE_USER_SITE=True -> must flag (exit 3)
    user_site_venv = tmp_path / "usersite-venv"
    venv.create(user_site_venv, system_site_packages=True, with_pip=False, symlinks=True)
    user_site_py = user_site_venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    res_user_enabled = subprocess.run(
        [str(user_site_py), str(guard_script), "--installed"],
        env=env_enabled,
        capture_output=True,
        text=True,
    )
    assert res_user_enabled.returncode == 3, res_user_enabled.stdout + res_user_enabled.stderr

    # 3. Forbidden artifact directly inside the venv's active site-packages -> must flag (exit 3)
    venv_site = Path(
        subprocess.check_output(
            [str(venv_py), "-c", "import site; print(site.getsitepackages()[0])"],
            env=env_enabled,
            text=True,
        ).strip()
    )
    (venv_site / "orjson-3.13.0.dist-info").mkdir(parents=True, exist_ok=True)
    res_contaminated = subprocess.run(
        [str(venv_py), str(guard_script), "--installed"],
        env=env_enabled,
        capture_output=True,
        text=True,
    )
    assert res_contaminated.returncode == 3, res_contaminated.stdout + res_contaminated.stderr


def test_start_macos_venv_recovery_behaviors(tmp_path):
    """Exercise start-macos.sh venv helper for clean, contaminated, error, and failed-rebuild paths."""
    import os
    import shutil
    import subprocess
    import sys

    if shutil.which("bash") is None or os.name == "nt":
        return

    repo_root = Path(__file__).resolve().parent.parent
    start_macos = (repo_root / "start-macos.sh").read_text(encoding="utf-8")
    begin_marker = "# --- BEGIN_APP_VENV_HELPERS ---"
    end_marker = "# --- END_APP_VENV_HELPERS ---"
    helpers = start_macos[start_macos.index(begin_marker) : start_macos.index(end_marker) + len(end_marker)]

    def make_workspace(name: str, *, pip_should_fail: bool = False):
        ws = tmp_path / name
        (ws / "scripts").mkdir(parents=True)
        (ws / "data").mkdir()
        (ws / "logs").mkdir()
        (ws / ".env").write_text("KEEP_ENV=1\n", encoding="utf-8")
        (ws / "data" / "keep.txt").write_text("user-data", encoding="utf-8")
        (ws / "logs" / "keep.log").write_text("user-log", encoding="utf-8")
        (ws / "requirements.txt").write_text("httpx\n", encoding="utf-8")
        (ws / "requirements-bootstrap.txt").write_text("pip\n", encoding="utf-8")
        shutil.copy2(repo_root / "scripts" / "check_no_orjson.py", ws / "scripts" / "check_no_orjson.py")

        # Fake base python that builds a lightweight fake venv at its final path
        fake_base = ws / "fake_base_py.sh"
        fail_flag = "1" if pip_should_fail else "0"
        fake_base.write_text(
            f"""#!/bin/bash
set -e
if [ "$1" = "-m" ] && [ "$2" = "venv" ]; then
  target="$3"
  mkdir -p "$target/bin" "$target/lib/site-packages"
  cat > "$target/bin/python3" <<'VPY'
#!/bin/bash
set -e
if [ "$1" = "-m" ] && [ "$2" = "pip" ] && [ "$3" = "--version" ]; then
  echo "pip 26.3"
  exit 0
fi
if [ "$1" = "-m" ] && [ "$2" = "pip" ] && [ "$3" = "install" ]; then
  if [ "{fail_flag}" = "1" ]; then
    echo "simulated network failure" >&2
    exit 1
  fi
  exit 0
fi
exec "{sys.executable}" "$@"
VPY
  chmod +x "$target/bin/python3"
  printf 'rebuilt\\n' > "$target/.marker"
  exit 0
fi
exec "{sys.executable}" "$@"
""",
            encoding="utf-8",
        )
        fake_base.chmod(0o755)
        return ws, fake_base

    def seed_existing_venv(ws: Path, *, guard_rc: int):
        vdir = ws / "venv"
        (vdir / "bin").mkdir(parents=True)
        (vdir / ".marker").write_text("original\n", encoding="utf-8")
        vpy = vdir / "bin" / "python3"
        vpy.write_text(
            f"""#!/bin/bash
if [ "$1" = "-m" ] && [ "$2" = "pip" ] && [ "$3" = "--version" ]; then
  echo "pip 26.3"
  exit 0
fi
if [ "$1" = "-m" ] && [ "$2" = "pip" ] && [ "$3" = "install" ]; then
  exit 0
fi
if [ "$1" = "scripts/check_no_orjson.py" ]; then
  echo "guard exit {guard_rc}" >&2
  exit {guard_rc}
fi
exec "{sys.executable}" "$@"
""",
            encoding="utf-8",
        )
        vpy.chmod(0o755)

    def run_helper(ws: Path, fake_base: Path):
        script = f"set -euo pipefail\n{helpers}\nensure_app_venv '{fake_base}' './venv/bin/python3'\n"
        return subprocess.run(["bash", "-c", script], cwd=ws, capture_output=True, text=True)

    def assert_user_state_untouched(ws: Path):
        assert (ws / ".env").read_text(encoding="utf-8") == "KEEP_ENV=1\n"
        assert (ws / "data" / "keep.txt").read_text(encoding="utf-8") == "user-data"
        assert (ws / "logs" / "keep.log").read_text(encoding="utf-8") == "user-log"
        assert list(ws.glob("venv.backup.*")) == []

    # Case 1: Confirmed contamination (exit 3) + successful rebuild at final ./venv path
    ws1, base1 = make_workspace("case_contaminated_ok", pip_should_fail=False)
    seed_existing_venv(ws1, guard_rc=3)
    r1 = run_helper(ws1, base1)
    assert r1.returncode == 0, r1.stdout + r1.stderr
    assert (ws1 / "venv" / ".marker").read_text(encoding="utf-8") == "rebuilt\n"
    assert (ws1 / "venv" / ".requirements_hash").is_file()
    assert_user_state_untouched(ws1)

    # Case 2: Guard execution error (exit 2) -> must NOT delete or move ./venv
    ws2, base2 = make_workspace("case_guard_error", pip_should_fail=False)
    seed_existing_venv(ws2, guard_rc=2)
    r2 = run_helper(ws2, base2)
    assert r2.returncode != 0
    assert "leaving ./venv untouched" in r2.stderr
    assert (ws2 / "venv" / ".marker").read_text(encoding="utf-8") == "original\n"
    assert_user_state_untouched(ws2)

    # Case 3: Confirmed contamination + failed rebuild -> restore original ./venv and refuse to launch
    ws3, base3 = make_workspace("case_rebuild_fail", pip_should_fail=True)
    seed_existing_venv(ws3, guard_rc=3)
    r3 = run_helper(ws3, base3)
    assert r3.returncode != 0
    assert "restoring previous ./venv" in r3.stderr
    assert "Previous ./venv was restored" in r3.stderr
    assert "will not launch with a contaminated environment" in r3.stderr
    assert (ws3 / "venv" / ".marker").read_text(encoding="utf-8") == "original\n"
    assert_user_state_untouched(ws3)

    # Case 4: Confirmed contamination + failed rebuild + restore mv failure ->
    # preserve surviving backup, report its path, do NOT claim restored, and do NOT launch.
    ws4, base4 = make_workspace("case_restore_fail", pip_should_fail=True)
    seed_existing_venv(ws4, guard_rc=3)
    restore_fail_script = f"""set -euo pipefail
{helpers}
mv() {{
    if [[ "$1" == venv.backup.* && "$2" == "venv" ]]; then
        return 1
    fi
    command mv "$@"
}}
if ensure_app_venv '{base4}' './venv/bin/python3'; then
    echo "UNEXPECTED_LAUNCH"
    exit 0
fi
exit 1
"""
    r4 = subprocess.run(["bash", "-c", restore_fail_script], cwd=ws4, capture_output=True, text=True)
    assert r4.returncode != 0
    assert "UNEXPECTED_LAUNCH" not in r4.stdout
    assert "Previous ./venv was restored" not in r4.stderr
    assert "will not launch with a contaminated environment" in r4.stderr
    backups4 = list(ws4.glob("venv.backup.*"))
    assert len(backups4) == 1, f"Expected surviving backup directory, got {backups4}"
    assert backups4[0].name in r4.stderr
    assert (backups4[0] / ".marker").read_text(encoding="utf-8") == "original\n"
    assert (ws4 / ".env").read_text(encoding="utf-8") == "KEEP_ENV=1\n"
    assert (ws4 / "data" / "keep.txt").read_text(encoding="utf-8") == "user-data"
    assert (ws4 / "logs" / "keep.log").read_text(encoding="utf-8") == "user-log"


@pytest.mark.parametrize("fail_op", ["chmod", "mv"])
def test_start_macos_standalone_chroma_rejects_failed_replacement(tmp_path, fail_op):
    """Failed chmod or mv during replacement must never fall back to a rejected cached binary."""
    import os
    import re
    import shutil
    import subprocess

    if shutil.which("bash") is None or os.name == "nt":
        return

    repo_root = Path(__file__).resolve().parent.parent
    start_macos = (repo_root / "start-macos.sh").read_text(encoding="utf-8")
    match = re.search(r"(?ms)^ensure_standalone_chroma_bin\(\) \{.*?^\}\n", start_macos)
    assert match is not None, "Could not locate ensure_standalone_chroma_bin() in start-macos.sh"
    fn_code = match.group(0)

    ws = tmp_path / f"fail_{fail_op}"
    target_dir = ws / "data" / "bin"
    target_dir.mkdir(parents=True)
    cached_bin = target_dir / "chroma"
    cached_bin.write_text("#!/bin/bash\necho 'OLD_REJECTED_BINARY_EXECUTED'\n", encoding="utf-8")
    cached_bin.chmod(0o755)

    fail_stub = f"{fail_op}() {{ return 1; }}\n"
    script = f"""set -euo pipefail
MACHINE_ARCH="arm64"
CHROMA_CLI_TAG="cli-1.4.4"
CHROMA_BIN=""
ODYSSEUS_CHROMA_BIN=""

curl() {{
    local out=""
    while [ "$#" -gt 0 ]; do
        if [ "$1" = "-o" ]; then
            out="$2"
            shift 2
            continue
        fi
        shift
    done
    printf '#!/bin/bash\\necho "NEW_VERIFIED_BINARY_EXECUTED"\\n' > "$out"
    return 0
}}

shasum() {{
    local line
    IFS= read -r line || true
    case "$line" in
        *.tmp.*) return 0 ;;
        *)       return 1 ;;
    esac
}}

{fail_stub}
{fn_code}

if ensure_standalone_chroma_bin && [ -x "$CHROMA_BIN" ]; then
    echo "CHROMA_STARTUP_CONTINUED:$CHROMA_BIN"
    "$CHROMA_BIN"
else
    echo "CHROMA_STARTUP_BLOCKED:CHROMA_BIN=$CHROMA_BIN"
fi
"""
    res = subprocess.run(["bash", "-c", script], cwd=ws, capture_output=True, text=True)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "OLD_REJECTED_BINARY_EXECUTED" not in res.stdout, res.stdout + res.stderr
    assert "CHROMA_STARTUP_CONTINUED" not in res.stdout, res.stdout + res.stderr
    assert "CHROMA_STARTUP_BLOCKED:CHROMA_BIN=\n" in res.stdout, res.stdout + res.stderr
    assert list((ws / "data" / "bin").glob("chroma.tmp.*")) == []


def test_start_macos_standalone_chroma_replaces_rejected_cached_binary_on_success(tmp_path):
    """When replacement download, checksum, chmod, and mv succeed, the new binary runs."""
    import os
    import re
    import shutil
    import subprocess

    if shutil.which("bash") is None or os.name == "nt":
        return

    repo_root = Path(__file__).resolve().parent.parent
    start_macos = (repo_root / "start-macos.sh").read_text(encoding="utf-8")
    match = re.search(r"(?ms)^ensure_standalone_chroma_bin\(\) \{.*?^\}\n", start_macos)
    assert match is not None, "Could not locate ensure_standalone_chroma_bin() in start-macos.sh"
    fn_code = match.group(0)

    ws = tmp_path / "replace_ok"
    target_dir = ws / "data" / "bin"
    target_dir.mkdir(parents=True)
    cached_bin = target_dir / "chroma"
    cached_bin.write_text("#!/bin/bash\necho 'OLD_REJECTED_BINARY_EXECUTED'\n", encoding="utf-8")
    cached_bin.chmod(0o755)

    script = f"""set -euo pipefail
MACHINE_ARCH="arm64"
CHROMA_CLI_TAG="cli-1.4.4"
CHROMA_BIN=""
ODYSSEUS_CHROMA_BIN=""

curl() {{
    local out=""
    while [ "$#" -gt 0 ]; do
        if [ "$1" = "-o" ]; then
            out="$2"
            shift 2
            continue
        fi
        shift
    done
    printf '#!/bin/bash\\necho "NEW_VERIFIED_BINARY_EXECUTED"\\n' > "$out"
    return 0
}}

shasum() {{
    local line
    IFS= read -r line || true
    case "$line" in
        *.tmp.*) return 0 ;;
        *)       return 1 ;;
    esac
}}

{fn_code}

if ensure_standalone_chroma_bin && [ -x "$CHROMA_BIN" ]; then
    echo "CHROMA_STARTUP_CONTINUED:$CHROMA_BIN"
    "$CHROMA_BIN"
else
    echo "CHROMA_STARTUP_BLOCKED:CHROMA_BIN=$CHROMA_BIN"
fi
"""
    res = subprocess.run(["bash", "-c", script], cwd=ws, capture_output=True, text=True)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "OLD_REJECTED_BINARY_EXECUTED" not in res.stdout
    assert "NEW_VERIFIED_BINARY_EXECUTED" in res.stdout
    assert "CHROMA_STARTUP_CONTINUED:" in res.stdout
    assert list((ws / "data" / "bin").glob("chroma.tmp.*")) == []


def test_start_macos_avoids_predictable_temp_and_pid_backup_collisions(tmp_path):
    """ensure_standalone_chroma_bin must use mktemp (not .tmp.$$) and recreate_contaminated_venv must not nest into a stale venv.backup.$$."""
    import os
    import re
    import shutil
    import subprocess

    if shutil.which("bash") is None or os.name == "nt":
        import pytest
        pytest.skip("POSIX bash required")

    repo_root = Path(__file__).resolve().parent.parent
    macos_text = (repo_root / "start-macos.sh").read_text(encoding="utf-8")

    # 1. Verify ensure_standalone_chroma_bin creates a unique mktemp file, never chroma.tmp.$$
    m_chroma = re.search(r"ensure_standalone_chroma_bin\(\) \{.*?\n\}", macos_text, re.DOTALL)
    assert m_chroma is not None
    ws = tmp_path / "chroma_mktemp"
    (ws / "data" / "bin").mkdir(parents=True)
    script = f"""set -euo pipefail
MACHINE_ARCH="arm64"
CHROMA_CLI_TAG="cli-1.4.4"
CHROMA_BIN=""
PREDICTABLE="$PWD/data/bin/chroma.tmp.$$"
ln -s /nonexistent_decoy "$PREDICTABLE"

curl() {{
    local out=""
    while [ "$#" -gt 0 ]; do
        if [ "$1" = "-o" ]; then out="$2"; shift 2; else shift; fi
    done
    if [ "$out" = "$PREDICTABLE" ]; then
        echo "USED_PREDICTABLE_TMP:$out"
        return 1
    fi
    echo "USED_UNIQUE_TMP:$out"
    printf '#!/usr/bin/env bash\\necho OK\\n' > "$out"
    return 0
}}
shasum() {{
    local line
    IFS= read -r line || true
    case "$line" in
        *.tmp.*) return 0 ;;
        *)       return 1 ;;
    esac
}}

{m_chroma.group(0)}

ensure_standalone_chroma_bin
test -L "$PREDICTABLE"
"""
    r1 = subprocess.run(["bash", "-c", script], cwd=ws, capture_output=True, text=True)
    assert r1.returncode == 0, r1.stdout + r1.stderr
    assert "USED_PREDICTABLE_TMP" not in r1.stdout
    assert "USED_UNIQUE_TMP:" in r1.stdout

    # 2. Verify recreate_contaminated_venv does not collide with a pre-existing venv.backup.$$ directory
    m_helpers = re.search(
        r"# --- BEGIN_APP_VENV_HELPERS ---\n(.*?)# --- END_APP_VENV_HELPERS ---",
        macos_text,
        re.DOTALL,
    )
    assert m_helpers is not None
    ws2 = tmp_path / "backup_collision"
    ws2.mkdir()
    (ws2 / "venv" / "bin").mkdir(parents=True)
    (ws2 / "venv" / ".marker").write_text("original-venv\n", encoding="utf-8")
    (ws2 / "venv" / "bin" / "python3").write_text("#!/usr/bin/env bash\nexit 3\n", encoding="utf-8")
    (ws2 / "venv" / "bin" / "python3").chmod(0o755)
    base_py = ws2 / "fake_base_py"
    base_py.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
    base_py.chmod(0o755)

    script2 = f"""set -euo pipefail
{m_helpers.group(1)}
mkdir -p "venv.backup.$$"
printf 'stale-backup\\n' > "venv.backup.$$/STALE"
if recreate_contaminated_venv '{base_py}' './venv/bin/python3'; then
    echo "UNEXPECTED_SUCCESS"
    exit 1
fi
test -f "./venv/.marker"
test ! -d "./venv/venv"
test -f "venv.backup.$$/STALE"
"""
    r2 = subprocess.run(["bash", "-c", script2], cwd=ws2, capture_output=True, text=True)
    assert r2.returncode == 0, r2.stdout + r2.stderr
    assert (ws2 / "venv" / ".marker").read_text(encoding="utf-8") == "original-venv\n"


def test_launch_windows_ps1_venv_recovery_behaviors():
    """Execute launch-windows.ps1 venv helpers under PowerShell when available."""
    import shutil
    import subprocess
    import pytest

    pwsh = shutil.which("pwsh") or shutil.which("powershell")
    if pwsh is None:
        pytest.skip("PowerShell (pwsh/powershell) is not installed on this host")

    repo_root = Path(__file__).resolve().parent.parent
    test_script = repo_root / "tests" / "test_launch_windows.ps1"
    res = subprocess.run(
        [pwsh, "-NoProfile", "-NonInteractive", "-File", str(test_script), "-RepoRoot", str(repo_root)],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert "ALL_WINDOWS_LAUNCHER_PS_TESTS_PASSED" in res.stdout


def test_start_macos_shebang_and_chroma_tmp_cleanup_on_interrupt_and_exit(tmp_path):
    """B2: start-macos.sh uses bash (supporting RANDOM) and cleans up chroma.tmp.* on interrupt or unexpected exit."""
    import re
    import subprocess

    repo_root = Path(__file__).resolve().parent.parent
    macos_text = (repo_root / "start-macos.sh").read_text(encoding="utf-8")
    first_line = macos_text.splitlines()[0].strip()
    assert first_line == "#!/bin/bash", f"Expected bash shebang for RANDOM support, got {first_line!r}"

    m_chroma = re.search(r"ensure_standalone_chroma_bin\(\) \{.*?\n\}", macos_text, re.DOTALL)
    assert m_chroma is not None, "ensure_standalone_chroma_bin() not found in start-macos.sh"

    # 1. Interrupted by SIGTERM mid-download must leave zero chroma.tmp.* files in data/bin
    ws_term = tmp_path / "chroma_sigterm"
    ws_term.mkdir()
    script_term = f"""set -euo pipefail
MACHINE_ARCH="arm64"
CHROMA_CLI_TAG="rust-bindings-1.5.9"
CHROMA_BIN=""
curl() {{
    local out=""
    while [ "$#" -gt 0 ]; do
        if [ "$1" = "-o" ]; then out="$2"; shift 2; else shift; fi
    done
    printf 'partial-bytes' > "$out"
    kill -TERM $$
}}
{m_chroma.group(0)}
ensure_standalone_chroma_bin
"""
    r_term = subprocess.run(["bash", "-c", script_term], cwd=ws_term, capture_output=True, text=True)
    assert r_term.returncode != 0
    leftovers_term = list((ws_term / "data" / "bin").glob("chroma.tmp.*"))
    assert leftovers_term == [], f"Leftover temp files after SIGTERM: {leftovers_term}"

    # 2. Unexpected exit mid-download must also leave zero chroma.tmp.* files in data/bin
    ws_exit = tmp_path / "chroma_exit"
    ws_exit.mkdir()
    script_exit = f"""set -euo pipefail
MACHINE_ARCH="arm64"
CHROMA_CLI_TAG="rust-bindings-1.5.9"
CHROMA_BIN=""
curl() {{
    local out=""
    while [ "$#" -gt 0 ]; do
        if [ "$1" = "-o" ]; then out="$2"; shift 2; else shift; fi
    done
    printf 'partial-bytes' > "$out"
    exit 1
}}
{m_chroma.group(0)}
ensure_standalone_chroma_bin
"""
    r_exit = subprocess.run(["bash", "-c", script_exit], cwd=ws_exit, capture_output=True, text=True)
    assert r_exit.returncode != 0
    leftovers_exit = list((ws_exit / "data" / "bin").glob("chroma.tmp.*"))
    assert leftovers_exit == [], f"Leftover temp files after unexpected exit: {leftovers_exit}"
