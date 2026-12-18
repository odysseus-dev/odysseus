"""Unit tests for the orjson / chromadb dependency-graph guard."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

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
    errors = guard.check_resolved_profiles(repo_root=tmp_path, python_versions=("3.14",))
    assert len(errors) == 4
    assert all("orjson==3.13.0" in e for e in errors)
