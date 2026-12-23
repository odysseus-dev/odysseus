"""Apfel adoption must not mistake another service on port 11435 for Apfel.

The macOS launcher used to treat any successful TCP connect as a running Apfel.
A user who moved Ollama (or another OpenAI-compatible server) to 11435 would
therefore have Apfel startup silently skipped. These tests pin the process
ownership / endpoint fingerprint check and the cleanup-ownership rule: the
launcher records APFEL_PID only when it starts the server itself.
"""
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "scripts" / "apfel_bootstrap.sh"
BASH = shutil.which("bash")

pytestmark = pytest.mark.skipif(BASH is None, reason="bash not available")


def _write_exe(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


def _fake_bin(tmp_path: Path) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_exe(
        bin_dir / "lsof",
        '#!/bin/bash\n'
        'if [ -n "$FAKE_LSOF_PID" ]; then echo "$FAKE_LSOF_PID"; exit 0; fi\n'
        "exit 1\n",
    )
    _write_exe(
        bin_dir / "ps",
        '#!/bin/bash\n'
        'if [ -n "$FAKE_PS_NAME" ]; then echo "$FAKE_PS_NAME"; exit 0; fi\n'
        "exit 1\n",
    )
    _write_exe(
        bin_dir / "curl",
        '#!/bin/bash\n'
        'if [ -n "$FAKE_CURL_BODY" ]; then printf "%s\\n" "$FAKE_CURL_BODY"; exit 0; fi\n'
        "exit 1\n",
    )
    _write_exe(
        bin_dir / "apfel",
        '#!/bin/bash\n'
        'printf "%s\\n" "$*" >> "$FAKE_APFEL_LOG"\n',
    )
    return bin_dir


def _run(
    tmp_path: Path,
    call: str,
    *,
    pid: str = "",
    name: str = "",
    curl_body: str = "",
) -> subprocess.CompletedProcess:
    bin_dir = _fake_bin(tmp_path)
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env["FAKE_LSOF_PID"] = pid
    env["FAKE_PS_NAME"] = name
    env["FAKE_CURL_BODY"] = curl_body
    env["FAKE_APFEL_LOG"] = str(tmp_path / "apfel.log")
    return subprocess.run(
        [BASH, "-c", f'source "{HELPER}"; {call}'],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )


def test_free_port_is_reported_free(tmp_path):
    result = _run(tmp_path, "apfel_port_state 11435")

    assert result.returncode == 0
    assert result.stdout.strip() == "free"


def test_listener_named_apfel_is_adopted(tmp_path):
    result = _run(tmp_path, "apfel_port_state 11435", pid="4242", name="apfel")

    assert result.returncode == 0
    assert result.stdout.strip() == "apfel 4242"


def test_compatible_endpoint_is_adopted_without_process_name(tmp_path):
    result = _run(
        tmp_path,
        "apfel_port_state 11435",
        pid="4242",
        name="apfel-wrapper",
        curl_body='{"data":[{"id":"apple-foundationmodel","owned_by":"apple"}]}',
    )

    assert result.returncode == 0
    assert result.stdout.strip() == "apfel 4242"


def test_non_apfel_listener_is_reported_as_other(tmp_path):
    result = _run(
        tmp_path,
        "apfel_port_state 11435",
        pid="4242",
        name="ollama",
        curl_body='{"data":[{"id":"llama3","owned_by":"library"}]}',
    )

    assert result.returncode == 0
    assert result.stdout.strip() == "other 4242 ollama"


def test_adopted_listener_leaves_apfel_pid_empty(tmp_path):
    result = _run(
        tmp_path,
        'APFEL_PID=""; bootstrap_apfel 11435; printf "PID=%s\\n" "$APFEL_PID"',
        pid="4242",
        name="apfel",
    )

    assert result.returncode == 0
    assert "already running" in result.stdout
    assert "PID=\n" in result.stdout
    assert not (tmp_path / "apfel.log").exists()


def test_non_apfel_listener_is_not_started_or_killed(tmp_path):
    result = _run(
        tmp_path,
        'APFEL_PID=""; bootstrap_apfel 11435; printf "PID=%s\\n" "$APFEL_PID"',
        pid="4242",
        name="ollama",
        curl_body='{"data":[{"id":"llama3","owned_by":"library"}]}',
    )

    assert result.returncode == 0
    assert "in use by ollama" in result.stdout
    assert "not stopping that process" in result.stdout
    assert "PID=\n" in result.stdout
    assert not (tmp_path / "apfel.log").exists()


def test_starting_apfel_records_pid_for_cleanup(tmp_path):
    result = _run(
        tmp_path,
        'APFEL_PID=""; bootstrap_apfel 11435; printf "PID=%s\\n" "$APFEL_PID"',
    )

    assert result.returncode == 0
    assert "Starting Apfel server" in result.stdout
    assert "PID=\n" not in result.stdout

    log = tmp_path / "apfel.log"
    deadline = time.time() + 2
    while not log.exists() and time.time() < deadline:
        time.sleep(0.01)
    assert log.read_text(encoding="utf-8").strip() == "--serve --port 11435"
