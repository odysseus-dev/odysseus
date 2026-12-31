"""Regression tests for cross-platform helper behavior."""

import os
import importlib.util
import sys
import types
from pathlib import Path

import pytest


_MODULE_PATH = Path(__file__).resolve().parents[1] / "core" / "platform_compat.py"
_SPEC = importlib.util.spec_from_file_location("platform_compat_under_test", _MODULE_PATH)
platform_compat = importlib.util.module_from_spec(_SPEC)
assert _SPEC and _SPEC.loader
_SPEC.loader.exec_module(platform_compat)


def _reset_bash_cache(monkeypatch):
    monkeypatch.setattr(platform_compat, "_BASH_CACHE", None)
    monkeypatch.setattr(platform_compat, "_BASH_PROBED", False)


def test_find_bash_tries_windows_exe_suffix(monkeypatch):
    _reset_bash_cache(monkeypatch)
    monkeypatch.setattr(platform_compat, "IS_WINDOWS", True)

    expected = r"C:\Program Files\Git\bin\bash.exe"

    def fake_which(name):
        return expected if name == "bash.exe" else None

    monkeypatch.setattr(platform_compat.shutil, "which", fake_which)
    monkeypatch.setattr(platform_compat.os.path, "exists", lambda _path: False)

    assert platform_compat.find_bash() == expected


def test_find_bash_checks_local_app_data_git_install(monkeypatch):
    _reset_bash_cache(monkeypatch)
    monkeypatch.setattr(platform_compat, "IS_WINDOWS", True)
    monkeypatch.setattr(platform_compat.shutil, "which", lambda _name: None)
    for env_name in platform_compat._WINDOWS_BASH_ROOT_ENV_VARS:
        monkeypatch.delenv(env_name, raising=False)
    monkeypatch.setenv("LocalAppData", r"C:\Users\alice\AppData\Local")

    expected = r"C:\Users\alice\AppData\Local\Git\bin\bash.exe"
    monkeypatch.setattr(platform_compat.os.path, "exists", lambda path: path == expected)

    assert platform_compat.find_bash() == expected


def test_find_bash_checks_local_app_data_programs_git_install(monkeypatch):
    _reset_bash_cache(monkeypatch)
    monkeypatch.setattr(platform_compat, "IS_WINDOWS", True)
    monkeypatch.setattr(platform_compat.shutil, "which", lambda _name: None)
    for env_name in platform_compat._WINDOWS_BASH_ROOT_ENV_VARS:
        monkeypatch.delenv(env_name, raising=False)
    monkeypatch.setenv("LocalAppData", r"C:\Users\alice\AppData\Local")

    expected = r"C:\Users\alice\AppData\Local\Programs\Git\bin\bash.exe"
    monkeypatch.setattr(platform_compat.os.path, "exists", lambda path: path == expected)

    assert platform_compat.find_bash() == expected


def test_find_bash_skips_windows_wsl_stub(monkeypatch):
    _reset_bash_cache(monkeypatch)
    monkeypatch.setattr(platform_compat, "IS_WINDOWS", True)

    stub = r"C:\WINDOWS\system32\bash.exe"
    expected = r"C:\Program Files\Git\bin\bash.exe"
    monkeypatch.setattr(
        platform_compat.shutil,
        "which",
        lambda name: stub if name == "bash" else None,
    )
    monkeypatch.setattr(platform_compat.os.path, "exists", lambda path: path == expected)

    assert platform_compat.find_bash() == expected


def test_ssh_exec_argv_builds_default_command():
    argv = platform_compat._ssh_exec_argv("alice@gpu-box", None, remote_cmd="echo ok")
    assert argv == ["ssh", "alice@gpu-box", "echo ok"]


def test_ssh_exec_argv_includes_port_and_options():
    argv = platform_compat._ssh_exec_argv(
        "alice@gpu-box",
        "2222",
        remote_cmd="tmux ls",
        connect_timeout=6,
        strict_host_key_checking=False,
    )
    assert argv == [
        "ssh",
        "-o",
        "ConnectTimeout=6",
        "-o",
        "StrictHostKeyChecking=no",
        "-p",
        "2222",
        "alice@gpu-box",
        "tmux ls",
    ]


def test_run_ssh_command_uses_built_argv(monkeypatch):
    captured = {}

    class _Result:
        returncode = 0
        stdout = "ok"
        stderr = ""

    def _fake_run(args, **kwargs):
        captured["args"] = list(args)
        captured["kwargs"] = kwargs
        return _Result()

    monkeypatch.setattr(platform_compat.subprocess, "run", _fake_run)

    result = platform_compat.run_ssh_command(
        "alice@gpu-box",
        "2200",
        "tmux ls",
        timeout=7,
        connect_timeout=3,
        strict_host_key_checking=True,
        text=False,
    )

    assert result.returncode == 0
    assert captured["args"] == [
        "ssh",
        "-o",
        "ConnectTimeout=3",
        "-o",
        "StrictHostKeyChecking=yes",
        "-p",
        "2200",
        "alice@gpu-box",
        "tmux ls",
    ]
    assert captured["kwargs"]["timeout"] == 7
    assert captured["kwargs"]["capture_output"] is True
    assert captured["kwargs"]["text"] is False


class _PwdBlocker:
    """Meta-path finder that makes ``import pwd`` fail, as it does on Windows."""

    def find_spec(self, fullname, path=None, target=None):
        if fullname == "pwd":
            raise ImportError("No module named 'pwd'")
        return None


def test_service_home_on_windows_never_imports_pwd(monkeypatch):
    monkeypatch.setattr(platform_compat, "IS_WINDOWS", True)
    monkeypatch.delitem(sys.modules, "pwd", raising=False)
    monkeypatch.setattr(sys, "meta_path", [_PwdBlocker(), *sys.meta_path])

    assert platform_compat.service_home() == Path.home()


def test_service_home_reads_the_passwd_entry_on_posix(monkeypatch, tmp_path):
    account_home = tmp_path / "service-account"
    fake_pwd = types.SimpleNamespace(
        getpwuid=lambda uid: types.SimpleNamespace(pw_dir=str(account_home))
    )
    monkeypatch.setattr(platform_compat, "IS_WINDOWS", False)
    monkeypatch.setitem(sys.modules, "pwd", fake_pwd)
    monkeypatch.setattr(platform_compat.os, "getuid", lambda: 1000, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "task-override"))

    assert platform_compat.service_home() == account_home


def test_service_home_falls_back_when_the_uid_has_no_passwd_entry(monkeypatch):
    def missing(uid):
        raise KeyError(uid)

    monkeypatch.setattr(platform_compat, "IS_WINDOWS", False)
    monkeypatch.setitem(sys.modules, "pwd", types.SimpleNamespace(getpwuid=missing))
    monkeypatch.setattr(platform_compat.os, "getuid", lambda: 4242, raising=False)

    assert platform_compat.service_home() == Path.home()


@pytest.mark.skipif(os.name == "nt", reason="ssh connection sharing needs unix sockets")
def test_run_ssh_command_can_share_one_login(monkeypatch):
    calls = []
    monkeypatch.setattr(platform_compat.subprocess, "run", lambda argv, **kw: calls.append(argv))
    platform_compat.run_ssh_command("host", None, "true", timeout=5)
    platform_compat.run_ssh_command("host", None, "true", timeout=5, reuse_connection=True)
    assert "ControlMaster=auto" not in calls[0]
    assert "ControlMaster=auto" in calls[1]
    assert calls[1][-2:] == ["host", "true"]
