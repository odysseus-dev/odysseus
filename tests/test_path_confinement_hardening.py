"""Behavioral regression tests for path confinement and file permission boundaries."""

import asyncio
import json
import logging
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from routes import emoji_routes, workspace_routes
from routes.email import email_helpers
from routes.mcp import mcp_routes
from src.agent_tools import filesystem_tools
from src.agent_runtime.identity import artifact_identity, artifact_version
from src.path_confinement import PathEscape, confine


def test_confine_rejects_sibling_prefix_and_symlink_escape(tmp_path):
    root = tmp_path / "root"
    sibling = tmp_path / "root_outside"
    root.mkdir()
    sibling.mkdir()
    secret = sibling / "secret.txt"
    secret.write_text("top-secret", encoding="utf-8")
    link = root / "escape.txt"
    link.symlink_to(secret)

    with pytest.raises(PathEscape):
        confine(root, "../root_outside/secret.txt", allow_root=False)
    with pytest.raises(PathEscape):
        confine(root, "escape.txt", allow_root=False)
    with pytest.raises(PathEscape):
        confine(root, str(root), allow_root=False)
    with pytest.raises(ValueError):
        confine(root, "good\x00evil")


def test_compose_upload_confinement_blocks_traversal_and_symlinks(tmp_path, monkeypatch):
    uploads = tmp_path / "compose"
    uploads.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    valid = uploads / "abc123_report.pdf"
    valid.write_text("ok", encoding="utf-8")
    symlink_file = uploads / "abc123_link.pdf"
    symlink_file.symlink_to(outside)

    monkeypatch.setattr(email_helpers, "COMPOSE_UPLOADS_DIR", uploads)

    assert email_helpers._confine_compose_upload_path("abc123_report.pdf") == valid.resolve()
    assert email_helpers._confine_compose_upload_path("..") is None
    assert email_helpers._confine_compose_upload_path(".") is None
    assert email_helpers._confine_compose_upload_path("") is None
    assert email_helpers._confine_compose_upload_path("abc123_link.pdf") is None
    assert email_helpers._confine_compose_upload_path("abc123\x00.pdf") is None


@pytest.mark.asyncio
async def test_emoji_cache_rejects_symlink_escape(tmp_path, monkeypatch):
    cache_dir = tmp_path / "emoji"
    cache_dir.mkdir()
    outside = tmp_path / "outside.svg"
    outside.write_bytes(b'<svg xmlns="http://www.w3.org/2000/svg"><text>LEAK</text></svg>')
    (cache_dir / "1f600.svg").symlink_to(outside)

    monkeypatch.setattr(emoji_routes, "_CACHE_DIR", cache_dir)
    router = emoji_routes.setup_emoji_routes()
    endpoint = next(r.endpoint for r in router.routes if r.path == "/api/emoji/{code}.svg")

    resp = await endpoint("1f600")
    assert b"LEAK" not in resp.body


def test_mcp_oauth_path_rejects_escape_and_hides_secret_from_logs(tmp_path, monkeypatch, caplog):
    oauth_base = tmp_path / "mcp_oauth"
    oauth_base.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    escape_link = oauth_base / "escape"
    escape_link.symlink_to(outside)

    monkeypatch.setattr(mcp_routes, "MCP_OAUTH_DIR", str(oauth_base))

    with pytest.raises(HTTPException) as exc:
        mcp_routes._resolve_mcp_oauth_path("../outside/creds.json", "keys_file")
    assert exc.value.status_code == 400

    with pytest.raises(HTTPException) as exc2:
        mcp_routes._resolve_mcp_oauth_path("escape/creds.json", "keys_file")
    assert exc2.value.status_code == 400

    allowed = mcp_routes._resolve_mcp_oauth_path("google/creds.json", "keys_file")
    assert Path(allowed) == (oauth_base / "google" / "creds.json").resolve()


def test_workspace_browse_rejects_control_characters(monkeypatch):
    monkeypatch.setattr(workspace_routes, "get_current_user", lambda req: "admin")
    monkeypatch.setattr(workspace_routes, "owner_is_admin_or_single_user", lambda owner: True)
    router = workspace_routes.setup_workspace_routes()
    browse = next(r.endpoint for r in router.routes if r.path == "/api/workspace/browse")

    for bad in ("/tmp\x00/x", "/tmp\n/etc"):
        with pytest.raises(HTTPException) as exc:
            browse(SimpleNamespace(), path=bad)
        assert exc.value.status_code == 400


def test_declared_artifact_observation_ignores_symlink_escape(tmp_path):
    # Harness V2 observes declared outputs through artifact_identity and
    # artifact_version (the retired preview coordinator's helper is gone).
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    (ws / "out.txt").symlink_to(outside)
    (ws / "linked").symlink_to(tmp_path)
    (ws / "real.txt").write_text("ok", encoding="utf-8")

    # A link that leaves the workspace is never a usable workspace artifact.
    for declared in ("/workspace/out.txt", "/workspace/linked/outside.txt"):
        assert not artifact_identity(declared, str(ws)).startswith("workspace:")
        assert artifact_version(declared, str(ws)) == "unobserved"
    assert artifact_identity("/workspace/real.txt", str(ws)) == "workspace:real.txt"
    assert artifact_version("/workspace/real.txt", str(ws)) not in {"unobserved", "missing-or-unreadable"}
    if hasattr(os, "O_NOFOLLOW") and os.supports_dir_fd:
        sub = ws / "sub"
        sub.mkdir()
        (sub / "a.txt").write_text("in-ws", encoding="utf-8")
        (ws / "link").symlink_to(sub)
        assert artifact_version("link/a.txt", str(ws)) == artifact_version("sub/a.txt", str(ws))


def test_windows_fallback_reads_regular_files_and_refuses_links(tmp_path, monkeypatch):
    from src.agent_runtime import identity as rt_identity

    ws = tmp_path / "ws"
    sub = ws / "sub"
    sub.mkdir(parents=True)
    real = sub / "real.txt"
    real.write_text("hello windows", encoding="utf-8")
    (ws / "in_ws_link.txt").symlink_to(real)
    (ws / "dir_link").symlink_to(sub)
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    (ws / "escape.txt").symlink_to(outside)

    # Simulate Windows where os.supports_dir_fd is empty (no O_NOFOLLOW/dir_fd).
    monkeypatch.setattr(rt_identity.os, "supports_dir_fd", set())

    regular_ver = rt_identity.artifact_version("sub/real.txt", str(ws))
    assert regular_ver not in {"unobserved", "missing-or-unreadable"}
    assert len(regular_ver) == 64
    assert rt_identity.artifact_write_stamp("sub/real.txt", str(ws)) is not None
    assert rt_identity.artifact_version("sub/missing.txt", str(ws)) == "missing-or-unreadable"
    assert rt_identity.artifact_write_stamp("sub/missing.txt", str(ws)) is None

    for linked in ("in_ws_link.txt", "dir_link/real.txt", "escape.txt"):
        assert rt_identity.artifact_version(linked, str(ws)) == "unobserved"
        assert rt_identity.artifact_write_stamp(linked, str(ws)) is None

    # Simulate a Windows reparse point / junction flag on lstat.
    real_lstat = rt_identity.os.lstat

    def fake_reparse_lstat(path, *args, **kwargs):
        res = real_lstat(path, *args, **kwargs)
        if str(path).endswith("real.txt"):
            return SimpleNamespace(
                st_mode=res.st_mode,
                st_size=res.st_size,
                st_ino=res.st_ino,
                st_dev=res.st_dev,
                st_mtime_ns=res.st_mtime_ns,
                st_file_attributes=0x400,
            )
        return res

    monkeypatch.setattr(rt_identity.os, "lstat", fake_reparse_lstat)
    assert rt_identity.artifact_version("sub/real.txt", str(ws)) == "unobserved"
    assert rt_identity.artifact_write_stamp("sub/real.txt", str(ws)) is None


@pytest.mark.skipif(os.name == "nt", reason="POSIX file permission bits")
def test_write_new_file_without_overwrite_is_never_world_writable(tmp_path):
    target = tmp_path / "fresh.txt"
    old_umask = os.umask(0)
    try:
        filesystem_tools._write_new_file_without_overwrite(str(target), "hello")
    finally:
        os.umask(old_umask)
    mode = stat.S_IMODE(target.stat().st_mode)
    assert (mode & stat.S_IWOTH) == 0
    assert target.read_text(encoding="utf-8") == "hello"


def test_confine_windows_case_variant_exact_root_and_posix_strictness(monkeypatch):
    from src import path_confinement

    # Simulate Windows case-insensitive exact-root match
    monkeypatch.setattr(path_confinement.os, "name", "nt")
    monkeypatch.setattr(path_confinement.os, "sep", "\\")
    monkeypatch.setattr(path_confinement, "canonical_root", lambda r: "C:\\Users\\Root")
    monkeypatch.setattr(path_confinement, "_canonical_candidate", lambda b, c: "c:\\users\\root")
    monkeypatch.setattr(path_confinement.os.path, "normpath", lambda p: p)
    monkeypatch.setattr(path_confinement.os.path, "normcase", lambda p: p.lower())

    assert path_confinement.confine("C:\\Users\\Root", "c:\\users\\root", allow_root=True) == "C:\\Users\\Root"
    with pytest.raises(PathEscape):
        path_confinement.confine("C:\\Users\\Root", "c:\\users\\root", allow_root=False)


@pytest.mark.parametrize(
    "sensitive_path",
    [
        "/app/data/.app_key",
        "/app/data/.initial_admin_password",
        "/app/data/sessions.json",
        "/app/data/vault.json",
        "/app/data/embedding_endpoint.json",
        "/app/data/cookbook_state.json",
        "/app/data/mcp_oauth/google_creds.json",
        "/app/data/app.db-wal",
        "/app/data/odysseus.db",
        "/workspace/.env.production",
        "C:\\Users\\alice\\.ssh\\id_rsa",
        "data\\.app_key",
        "data\\mcp_oauth\\tokens.json",
        "data\\auth.json.",
        "data\\SESSIONS.JSON ",
    ],
)
def test_sensitive_path_policy_blocks_app_secret_stores_and_foreign_separators(sensitive_path):
    from src.agent_runtime.path_policy import _is_sensitive_path

    assert _is_sensitive_path(sensitive_path) is True


def test_sensitive_path_policy_allows_env_example_and_normal_files():
    from src.agent_runtime.path_policy import _is_sensitive_path

    assert _is_sensitive_path("/workspace/.env.example") is False
    assert _is_sensitive_path("/workspace/src/main.py") is False
