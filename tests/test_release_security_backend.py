"""Backend release security regression tests.

Covers:
  - Email inline image raster allowlist and nosniff header
  - Docker entrypoint captures UID before prepending /app/.local/bin to PATH
  - Email attachment-as-doc owner scoping, ownerless session/gallery rejection,
    and owner assignment for sessionless PDF attachment documents
  - Interactive activity middleware skips unauthenticated requests only when
    AUTH_ENABLED is true and auth is configured
  - YouTubeTool channel URL allowlist, canonical watch URLs, and fallback safety
  - Local path classification and non-admin workspace read checks for web_fetch
    and pdf_extract
  - Model allowlist enforcement in do_pipeline and POST /api/presets/expand
  - Non-admin scheduled task/check-in MCP and integration gates, plus
    resume_task authority resealing without widening grants or denies
"""

from __future__ import annotations

import ast
import asyncio
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
import json
import ntpath
import os
from pathlib import Path
import subprocess
import sys
import types
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool, StaticPool
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from tests.helpers.import_state import clear_fake_database_modules

clear_fake_database_modules()

import core.auth as core_auth
import core.database as cdb
import routes.task.task_routes as task_routes
from routes.preset_routes import setup_preset_routes
from src import ai_interaction, tool_capabilities
import src.tools.system as system_mod
from core.database import ScheduledTask, TaskRun
from src.agent_runtime.authority import (
    OperationGrant,
    RequestAuthority,
    restore_task_authority,
    task_needs_permission,
    seal_task_authority,
)
from src.agent_tools.web_tools import PdfExtractTool, WebFetchTool, YouTubeTool
from src.task_action_policy import admin_only_task_reason
from src.task_scheduler import TaskScheduler
from src.tool_capabilities import (
    ResultIntegrity,
    ToolEffect,
    capabilities_for_action,
    delegated_tool_is_blocked,
)
from src.tool_execution import _active_workspace


REPO_ROOT = Path(__file__).resolve().parent.parent
_MCP_TARGET = "mcp__team_chat__send_message"
_MCP_REASON = "Sending the result through an MCP server requires admin privileges"


def _restore_module_binding(monkeypatch, name, module):
    monkeypatch.setitem(sys.modules, name, module)
    parent_name, _, attr = name.rpartition(".")
    parent = sys.modules.get(parent_name)
    if parent is not None:
        monkeypatch.setattr(parent, attr, module, raising=False)


def _build_email_app(monkeypatch, *, owner: str = "alice") -> tuple[FastAPI, TestClient]:
    from routes.email import email_helpers, email_routes

    monkeypatch.setattr(email_routes, "_start_poller", lambda: None)
    router = email_routes.setup_email_routes()
    app = FastAPI()
    app.dependency_overrides[email_helpers.require_email_read] = lambda: owner
    app.dependency_overrides[email_helpers.require_email_browser_session] = lambda: owner
    app.dependency_overrides[email_helpers.require_email_browser_session_owner] = lambda: owner
    app.include_router(router)
    return app, TestClient(app)


class _FakeIMAP:
    def __init__(self, raw_bytes: bytes):
        self._raw = raw_bytes

    def select(self, folder: str, readonly: bool = True):
        return ("OK", [b"1"])


def _patch_imap(monkeypatch, raw_bytes: bytes):
    from routes.email import email_routes

    @contextmanager
    def _fake_imap(account_id=None, owner=None):
        yield _FakeIMAP(raw_bytes)

    monkeypatch.setattr(email_routes, "_imap", _fake_imap)
    monkeypatch.setattr(
        email_routes,
        "_imap_uid_fetch",
        lambda conn, uid, query: ("OK", [(b"1 (RFC822)", raw_bytes)]),
    )


def _inline_image_email(subtype: str, cid: str, payload: bytes, filename: str) -> bytes:
    msg = EmailMessage()
    msg["From"] = "sender@example.com"
    msg["To"] = "alice@example.com"
    msg["Subject"] = "inline test"
    msg.set_content("body")
    msg.add_related(payload, maintype="image", subtype=subtype, cid=f"<{cid}>", filename=filename)
    return msg.as_bytes()


def test_inline_image_downloads_svg_shows_png_and_refuses_other_types(monkeypatch, tmp_path):
    from routes.email import email_routes

    extract_dir = tmp_path / "extract"
    extract_dir.mkdir()
    png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"

    monkeypatch.setattr(
        email_routes,
        "attachment_extract_dir",
        lambda folder, uid, owner=None, account_id=None: extract_dir,
    )

    def _fake_extract(msg, idx, target_dir):
        out = Path(target_dir) / f"part_{idx}.png"
        out.write_bytes(png_bytes)
        return out

    monkeypatch.setattr(email_routes, "_extract_attachment_to_disk", _fake_extract)
    _, client = _build_email_app(monkeypatch)

    svg_raw = _inline_image_email("svg+xml", "xss", b"<svg onload=alert(1)/>", "x.svg")
    _patch_imap(monkeypatch, svg_raw)
    resp_svg = client.get("/api/email/inline-image/1", params={"cid": "xss"})
    assert resp_svg.status_code == 200
    assert resp_svg.headers["content-disposition"].startswith("attachment;")
    assert resp_svg.headers.get("x-content-type-options") == "nosniff"

    html_raw = svg_raw.replace(b"image/svg+xml", b"text/html").replace(b"Content-Disposition: inline", b"Content-Disposition: attachment")
    assert b"text/html" in html_raw and b"Content-Disposition: attachment" in html_raw
    _patch_imap(monkeypatch, html_raw)
    resp_html = client.get("/api/email/inline-image/1", params={"cid": "xss"})
    assert resp_html.status_code == 415 and "not an image" in resp_html.text

    png_raw = _inline_image_email("png", "ok", png_bytes, "ok.png")
    _patch_imap(monkeypatch, png_raw)
    resp_png = client.get("/api/email/inline-image/1", params={"cid": "ok"})
    assert resp_png.status_code == 200
    assert resp_png.headers["content-type"].startswith("image/png")
    assert resp_png.headers["content-disposition"].startswith("inline;")
    assert resp_png.headers.get("x-content-type-options") == "nosniff"


def test_entrypoint_reads_uid_before_local_bin_path(tmp_path):
    script = (REPO_ROOT / "docker" / "entrypoint.sh").read_text(encoding="utf-8")
    uid_line = 'CURRENT_UID="$(id -u)"'
    path_line = 'export PATH="$USER_PATH"'
    if_line = 'if [ "$CURRENT_UID" -eq 0 ]; then'

    assert uid_line in script
    assert path_line in script
    assert if_line in script
    uid_idx = script.index(uid_line)
    path_idx = script.index(path_line)
    if_idx = script.index(if_line)
    # Root gets the longer PATH only once nothing but gosu, by full path, is left to run.
    assert uid_idx < if_idx < path_idx

    local_bin = tmp_path / "local_bin"
    local_bin.mkdir()
    sentinel = tmp_path / "fake_id_ran"
    fake_uid = str(os.getuid() + 12345)
    fake_id = local_bin / "id"
    fake_id.write_text(f"#!/bin/sh\ntouch '{sentinel}'\necho {fake_uid}\n", encoding="utf-8")
    fake_id.chmod(0o755)

    segment = script[uid_idx:if_idx].replace("/app/.local/bin", str(local_bin))
    probe = f'set -e\n{segment}\nprintf "%s" "$CURRENT_UID"\n'
    res = subprocess.run(["sh", "-c", probe], capture_output=True, text=True, check=True)

    assert not sentinel.exists()
    assert res.stdout.strip() == str(os.getuid())


def test_attachment_as_doc_scoping_and_ownerless_rejection(monkeypatch, tmp_path):
    import core.database as core_db
    import src.database as src_db
    import src.auth_helpers as auth_helpers
    from routes.email import email_routes

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    tables = [
        core_db.Session.__table__,
        core_db.Document.__table__,
        core_db.DocumentVersion.__table__,
        core_db.GalleryAlbum.__table__,
        core_db.GalleryImage.__table__,
    ]
    core_db.Base.metadata.create_all(bind=engine, tables=tables)
    TestSession = sessionmaker(bind=engine)

    monkeypatch.setattr(core_db, "SessionLocal", TestSession)
    monkeypatch.setattr(src_db, "SessionLocal", TestSession)
    monkeypatch.setattr(auth_helpers, "get_current_user", lambda request: "alice")

    db = TestSession()
    try:
        db.add(core_db.Session(id="s-alice", name="A", endpoint_url="http://x", model="m", owner="alice"))
        db.add(core_db.Session(id="s-orphan", name="O", endpoint_url="http://x", model="m", owner=None))
        db.add(core_db.Document(id="d-alice", session_id="s-alice", owner="alice", title="a", current_content="a", is_active=True))
        db.add(core_db.Document(id="d-bob", session_id=None, owner="bob", title="b", current_content="b", is_active=True))
        db.add(core_db.Document(id="d-orphan", session_id=None, owner=None, title="o", current_content="o", is_active=True))
        db.add(core_db.Document(id="d-orphan-sess", session_id="s-orphan", owner=None, title="os", current_content="os", is_active=True))
        db.add(core_db.GalleryImage(id="g-orphan", filename="orphan.png", owner=None, is_active=True))
        db.commit()
    finally:
        db.close()

    extract_dir = tmp_path / "att"
    extract_dir.mkdir()
    msg = EmailMessage()
    msg["From"] = "sender@example.com"
    msg["To"] = "alice@example.com"
    msg["Subject"] = "doc"
    msg.set_content("body")
    msg.add_attachment(b"hello world", maintype="text", subtype="plain", filename="note.txt")
    _patch_imap(monkeypatch, msg.as_bytes())
    monkeypatch.setattr(
        email_routes,
        "attachment_extract_dir",
        lambda folder, uid, owner=None, account_id=None: extract_dir,
    )

    _, client = _build_email_app(monkeypatch, owner="alice")

    resp = client.post("/api/email/attachment-as-doc/1/0")
    assert resp.status_code == 200
    new_doc_id = resp.json()["doc_id"]

    db = TestSession()
    try:
        new_doc = db.query(core_db.Document).filter_by(id=new_doc_id).one()
        assert new_doc.owner == "alice"
        assert new_doc.is_active is True
        # Inactive means deleted: the library would no longer list these.
        for kept in ("d-alice", "d-bob", "d-orphan", "d-orphan-sess"):
            assert db.query(core_db.Document).filter_by(id=kept).one().is_active is True
        assert db.query(core_db.Document).filter_by(id="d-orphan").one().owner is None
    finally:
        db.close()

    assert client.post("/api/email/compose-from-odysseus", json={"kind": "document", "id": "d-orphan"}).status_code == 404
    assert client.post("/api/email/compose-from-odysseus", json={"kind": "document", "id": "d-orphan-sess"}).status_code == 404
    assert client.post("/api/email/compose-from-odysseus", json={"kind": "document", "id": "d-bob"}).status_code == 404
    assert client.post("/api/email/compose-from-odysseus", json={"kind": "gallery", "id": "g-orphan"}).status_code == 404


def test_attachment_pdf_sets_owner_when_sessionless(monkeypatch, tmp_path):
    import core.database as core_db
    import src.database as src_db
    import src.auth_helpers as auth_helpers
    import src.constants as constants
    import src.pdf_form_doc as pdf_form_doc
    import src.pdf_forms as pdf_forms
    from routes.email import email_routes

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    core_db.Base.metadata.create_all(
        bind=engine,
        tables=[core_db.Session.__table__, core_db.Document.__table__, core_db.DocumentVersion.__table__],
    )
    TestSession = sessionmaker(bind=engine)
    monkeypatch.setattr(core_db, "SessionLocal", TestSession)
    monkeypatch.setattr(src_db, "SessionLocal", TestSession)
    monkeypatch.setattr(auth_helpers, "get_current_user", lambda request: "alice")
    monkeypatch.setattr(constants, "UPLOAD_DIR", str(tmp_path / "uploads"))
    monkeypatch.setattr(pdf_forms, "has_form_fields", lambda path: False)

    passed_owners = []

    def _create_plain(session_id, upload_id, title, body_text=None, owner=None):
        passed_owners.append(owner)
        db = TestSession()
        try:
            doc = core_db.Document(
                id="pdf-ownerless",
                session_id=session_id,
                owner=None,
                title=title,
                current_content=body_text or "",
                is_active=True,
            )
            db.add(doc)
            db.commit()
            return doc.id
        finally:
            db.close()

    monkeypatch.setattr(pdf_form_doc, "create_plain_pdf_document", _create_plain)

    extract_dir = tmp_path / "att_pdf"
    extract_dir.mkdir()
    msg = EmailMessage()
    msg["From"] = "sender@example.com"
    msg["To"] = "alice@example.com"
    msg["Subject"] = "pdf"
    msg.set_content("body")
    msg.add_attachment(b"%PDF-1.4\n%%EOF\n", maintype="application", subtype="pdf", filename="file.pdf")
    _patch_imap(monkeypatch, msg.as_bytes())
    monkeypatch.setattr(
        email_routes,
        "attachment_extract_dir",
        lambda folder, uid, owner=None, account_id=None: extract_dir,
    )

    _, client = _build_email_app(monkeypatch, owner="alice")
    resp = client.post("/api/email/attachment-as-doc/1/0")
    assert resp.status_code == 200
    assert resp.json()["doc_id"] == "pdf-ownerless"
    assert passed_owners == ["alice"]

    db = TestSession()
    try:
        assert db.query(core_db.Document).filter_by(id="pdf-ownerless").one().owner == "alice"
    finally:
        db.close()


def _load_interactive_middleware(*, auth_enabled: bool = True):
    src = (REPO_ROOT / "app.py").read_text(encoding="utf-8")
    tree = ast.parse(src, filename="app.py")
    cls_node = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "_InteractiveActivityMiddleware"
    )
    mod = ast.Module(body=[cls_node], type_ignores=[])

    async def _stop_own_background_tasks(request, *, reason):
        return None

    ns = {"_BaseHTTPMiddleware": BaseHTTPMiddleware, "AUTH_ENABLED": auth_enabled, "asyncio": asyncio,
          "_stop_own_background_tasks": _stop_own_background_tasks}
    exec(compile(mod, "app.py", "exec"), ns)
    return ns["_InteractiveActivityMiddleware"]


def test_interactive_middleware_auth_and_single_user_modes(monkeypatch):
    import src.interactive_gate as gate

    tracked: list[tuple[str, str]] = []

    @asynccontextmanager
    async def _fake_track(path: str = "", method: str = ""):
        tracked.append((path, method))
        yield

    monkeypatch.setattr(gate, "should_track_interactive_request", lambda p, m="GET": True)
    monkeypatch.setattr(gate, "track_interactive_request", _fake_track)

    MiddlewareAuthOn = _load_interactive_middleware(auth_enabled=True)
    app = FastAPI()
    app.state.auth_manager = types.SimpleNamespace(is_configured=True)
    app.add_middleware(MiddlewareAuthOn)

    @app.middleware("http")
    async def _skip_login(request, call_next):
        # What the login check records for a visitor on a page without login.
        request.state.skipped_login = True
        return await call_next(request)

    @app.get("/api/ping")
    async def ping():
        return JSONResponse({"ok": True})

    assert TestClient(app).get("/api/ping").status_code == 200
    assert tracked == []

    authed_app = FastAPI()
    authed_app.state.auth_manager = types.SimpleNamespace(is_configured=True)
    authed_app.add_middleware(MiddlewareAuthOn)

    @authed_app.middleware("http")
    async def _set_user(request, call_next):
        request.state.current_user = "alice"
        return await call_next(request)

    @authed_app.get("/api/ping")
    async def ping_authed():
        return JSONResponse({"ok": True})

    assert TestClient(authed_app).get("/api/ping").status_code == 200
    assert tracked == [("/api/ping", "GET")]

    tracked.clear()
    open_app = FastAPI()
    open_app.state.auth_manager = types.SimpleNamespace(is_configured=False)
    open_app.add_middleware(MiddlewareAuthOn)

    @open_app.get("/api/ping")
    async def ping_open():
        return JSONResponse({"ok": True})

    assert TestClient(open_app).get("/api/ping").status_code == 200
    assert tracked == [("/api/ping", "GET")]

    # AUTH_ENABLED=false must keep tracking even when auth.json exists (is_configured=True).
    tracked.clear()
    MiddlewareAuthOff = _load_interactive_middleware(auth_enabled=False)
    single_user_app = FastAPI()
    single_user_app.state.auth_manager = types.SimpleNamespace(is_configured=True)
    single_user_app.add_middleware(MiddlewareAuthOff)

    @single_user_app.get("/api/ping")
    async def ping_single():
        return JSONResponse({"ok": True})

    assert TestClient(single_user_app).get("/api/ping").status_code == 200
    assert tracked == [("/api/ping", "GET")]


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://127.0.0.1:8000/secret",
        "http://169.254.169.254/latest/meta-data/",
        "http://www.youtube.com/@channel",
        "https://evil.example.com/@channel",
        "https://youtube.com.evil.example/videos",
        r"https://127.0.0.1\@www.youtube.com/videos",
        "https://www.youtube.com:8080/@channel",
        "https://www.youtube.com/redirect?q=http://169.254.169.254/",
        "javascript:alert(1)",
        "--exec=id",
    ],
)
def test_youtube_latest_channel_video_rejects_invalid_targets(monkeypatch, bad_url):
    tool = YouTubeTool()

    async def _boom(*args, **kwargs):
        raise AssertionError("_ytdlp_json / search must not be called for invalid target")

    monkeypatch.setattr(tool, "_ytdlp_json", _boom)
    monkeypatch.setattr(tool, "_resolve_channel_from_search", _boom)

    result = asyncio.run(tool._latest_channel_video(bad_url))
    assert result["exit_code"] == 1
    assert result["failure_kind"] == "invalid_target"


def test_youtube_latest_channel_rejects_poisoned_resolved_channel_and_canonicalizes(monkeypatch):
    tool = YouTubeTool()
    calls: list[str] = []

    async def _fake_ytdlp(url, *, timeout, flat_playlist=False, playlist_end=5):
        calls.append(url)
        if url == "https://www.youtube.com/@missing/videos":
            return {"success": False, "error": "404"}
        if url.startswith("ytsearch10:"):
            return {
                "success": True,
                "data": {
                    "entries": [{
                        "title": "missing official",
                        "channel": "missing",
                        "channel_url": r"https://127.0.0.1\@www.youtube.com/@missing",
                        "view_count": 500,
                    }]
                },
            }
        raise AssertionError(f"unexpected URL passed to _ytdlp_json: {url}")

    monkeypatch.setattr(tool, "_ytdlp_json", _fake_ytdlp)
    result = asyncio.run(tool._latest_channel_video("https://www.youtube.com/@missing?foo=bar"))
    assert result["exit_code"] == 1
    assert calls[0] == "https://www.youtube.com/@missing/videos"
    assert len(calls) == 2

    # Metadata action canonicalizes watch URL and rejects backslash/userinfo/port targets.
    seen_meta: list[str] = []

    async def _fake_meta(url):
        seen_meta.append(url)
        return {"output": "ok", "exit_code": 0}

    monkeypatch.setattr(tool, "_metadata", _fake_meta)
    bad = asyncio.run(tool.execute(json.dumps({"action": "metadata", "url": r"https://evil.com\@www.youtube.com/watch?v=abcdefghijk"}), {}))
    assert bad["exit_code"] == 1 and bad["failure_kind"] == "invalid_target"
    good = asyncio.run(tool.execute(json.dumps({"action": "metadata", "url": "https://youtu.be/abcdefghijk?si=123"}), {}))
    assert good["exit_code"] == 0
    assert seen_meta == ["https://www.youtube.com/watch?v=abcdefghijk"]


def test_youtube_plain_display_name_falls_back_to_search(monkeypatch):
    tool = YouTubeTool()
    calls: list[str] = []

    async def _fake_ytdlp(url, *, timeout, flat_playlist=False, playlist_end=5):
        calls.append(url)
        if url.startswith("ytsearch10:"):
            return {
                "success": True,
                "data": {
                    "entries": [{
                        "title": "Example video",
                        "channel": "Example Name",
                        "channel_url": "https://www.youtube.com/@examplename",
                        "view_count": 1000,
                    }]
                },
            }
        if url == "https://www.youtube.com/@examplename/videos":
            return {"success": True, "data": {"entries": [{"id": "vid1", "title": "Latest"}]}}
        raise AssertionError(f"unexpected URL: {url}")

    monkeypatch.setattr(tool, "_ytdlp_json", _fake_ytdlp)
    result = asyncio.run(tool._latest_channel_video("Example Name"))
    assert result["exit_code"] == 0
    assert calls == [
        "ytsearch10:Example Name official YouTube channel",
        "https://www.youtube.com/@examplename/videos",
    ]


class _FakeAuthManager:
    def __init__(self, *, admins: set[str] | None = None, privileges: dict[str, dict] | None = None):
        self.is_configured = True
        self._admins = set(admins or ())
        self._privileges = dict(privileges or {})

    def is_admin(self, user: str) -> bool:
        return user in self._admins

    def get_privileges(self, user: str) -> dict:
        return self._privileges.get(user, {})


class _FakeRequest:
    def __init__(self, body, **state):
        self._body = body
        self.state = SimpleNamespace(**state)
        self.app = SimpleNamespace(state=SimpleNamespace(auth_manager=None))

    async def json(self):
        return self._body


def _expand_endpoint():
    router = setup_preset_routes(MagicMock())
    for route in router.routes:
        if getattr(route, "path", "") == "/api/presets/expand" and "POST" in getattr(route, "methods", set()):
            return route.endpoint
    raise AssertionError("POST /api/presets/expand route not registered")


@pytest.mark.parametrize(
    "payload",
    [
        "/workspace/private.pdf",
        json.dumps({"path": "/workspace/private.pdf"}),
        json.dumps({"url": "/workspace/private.pdf"}),
        r"\workspace\private.pdf",
        r"\\workspace\private.pdf",
        json.dumps({"path": r"\workspace\private.pdf"}),
        json.dumps({"url": r"\\workspace\private.pdf"}),
        r"C:\Users\alice\private.pdf",
        r"file:\\\workspace\private.pdf",
    ],
)
def test_pdf_extract_classifies_local_paths_on_non_posix(monkeypatch, payload):
    monkeypatch.setattr(tool_capabilities.os, "path", ntpath)
    monkeypatch.setattr(ntpath, "isabs", lambda p: len(p) >= 3 and p[1:3] in (":\\", ":/"))

    caps = capabilities_for_action("pdf_extract", payload)
    assert ToolEffect.READ_WORKSPACE in caps.effects
    assert caps.result_integrity == ResultIntegrity.WORKSPACE_UNTRUSTED
    assert delegated_tool_is_blocked("pdf_extract", payload) is True


def test_pdf_extract_public_url_not_classified_local():
    caps = capabilities_for_action("pdf_extract", json.dumps({"url": "https://example.com/public.pdf"}))
    assert ToolEffect.READ_WORKSPACE not in caps.effects
    assert delegated_tool_is_blocked("pdf_extract", json.dumps({"url": "https://example.com/public.pdf"})) is False


@pytest.mark.parametrize("source", ["/workspace/secret.txt", "file:///workspace/secret.txt"])
def test_web_fetch_blocks_non_admin_workspace_read(monkeypatch, tmp_path, source):
    secret = "TOP_SECRET_VALUE"
    (tmp_path / "secret.txt").write_text(secret)
    monkeypatch.setattr("src.auth_helpers._auth_disabled", lambda: False)
    monkeypatch.setattr("core.auth.AuthManager", lambda: _FakeAuthManager(admins={"admin"}))

    token = _active_workspace.set(str(tmp_path))
    try:
        result = asyncio.run(WebFetchTool().execute(source, {"owner": "alice"}))
    finally:
        _active_workspace.reset(token)

    assert result["exit_code"] == 1
    assert secret not in str(result.get("output") or "")
    assert "admin" in str(result.get("error") or "").lower()


def test_pdf_extract_blocks_non_admin_local_workspace_read(monkeypatch, tmp_path):
    pdf = tmp_path / "secret.pdf"
    pdf.write_bytes(b"%PDF-1.4\n%%EOF\n")
    monkeypatch.setattr("src.auth_helpers._auth_disabled", lambda: False)
    monkeypatch.setattr("core.auth.AuthManager", lambda: _FakeAuthManager(admins={"admin"}))

    token = _active_workspace.set(str(tmp_path))
    try:
        result = asyncio.run(
            PdfExtractTool().execute(json.dumps({"path": "/workspace/secret.pdf", "query": "title"}), {"owner": "alice"})
        )
    finally:
        _active_workspace.reset(token)

    assert result["exit_code"] == 1
    assert "admin" in str(result.get("error") or "").lower()


def test_web_fetch_blocks_non_admin_traversal_and_batch(monkeypatch, tmp_path):
    secret = "TMP_SECRET"
    target = tmp_path / "tmp_secret.txt"
    target.write_text(secret)
    monkeypatch.setattr("src.auth_helpers._auth_disabled", lambda: False)
    monkeypatch.setattr("core.auth.AuthManager", lambda: _FakeAuthManager(admins={"admin"}))
    monkeypatch.setattr("src.tool_execution._tool_path_roots", lambda: [str(tmp_path)])

    token = _active_workspace.set(None)
    try:
        trav = asyncio.run(WebFetchTool().execute(f"/workspace/..{target}", {"owner": "alice"}))
    finally:
        _active_workspace.reset(token)
    assert trav["exit_code"] == 1
    assert secret not in str(trav.get("output") or "")

    token = _active_workspace.set(str(tmp_path))
    try:
        batch = asyncio.run(
            WebFetchTool().execute(
                json.dumps({"urls": ["/workspace/tmp_secret.txt", "file:///workspace/tmp_secret.txt"]}),
                {"owner": "alice"},
            )
        )
    finally:
        _active_workspace.reset(token)
    assert batch["exit_code"] == 1
    assert secret not in str(batch.get("output") or "")


def test_web_fetch_allows_admin_workspace_read(monkeypatch, tmp_path):
    (tmp_path / "note.txt").write_text("admin ok")
    monkeypatch.setattr("src.auth_helpers._auth_disabled", lambda: False)
    monkeypatch.setattr("core.auth.AuthManager", lambda: _FakeAuthManager(admins={"admin"}))

    token = _active_workspace.set(str(tmp_path))
    try:
        result = asyncio.run(WebFetchTool().execute("/workspace/note.txt", {"owner": "admin"}))
    finally:
        _active_workspace.reset(token)

    assert result["exit_code"] == 0
    assert "admin ok" in result["output"]


def test_do_pipeline_enforces_allowed_models_and_block_all(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(ai_interaction, "_resolve_model", lambda spec, owner=None: ("http://endpoint.local/v1", spec, {}))

    async def fake_llm(url, model, messages, **kwargs):
        calls.append(model)
        return "step output"

    fake_auth = _FakeAuthManager(
        privileges={
            "alice": {"allowed_models": ["small-model"]},
            "bob": {"block_all_models": True},
        }
    )
    monkeypatch.setattr("src.llm_core.llm_call_async", fake_llm)
    monkeypatch.setattr("src.model_policy.auth_disabled", lambda: False)
    monkeypatch.setattr("core.auth.get_auth_manager", lambda: fake_auth)

    blocked = asyncio.run(
        ai_interaction.do_pipeline(
            json.dumps({"steps": [{"model": "small-model", "instruction": "draft"}, {"model": "big-model", "instruction": "critique"}]}),
            owner="alice",
        )
    )
    assert "error" in blocked and "big-model" in blocked["error"]
    assert calls == []

    blocked_all = asyncio.run(
        ai_interaction.do_pipeline(json.dumps({"steps": [{"model": "small-model", "instruction": "draft"}]}), owner="bob")
    )
    assert "error" in blocked_all and calls == []

    ok = asyncio.run(
        ai_interaction.do_pipeline(json.dumps({"steps": [{"model": "small-model", "instruction": "draft"}]}), owner="alice")
    )
    assert "error" not in ok and calls == ["small-model"]


@pytest.mark.parametrize("requested,resolved", [("big-model", "big-model"), ("", "big-default")])
def test_preset_expand_enforces_allowed_models(monkeypatch, requested, resolved):
    calls: list[str] = []
    monkeypatch.setattr("src.ai_interaction._resolve_model", lambda spec, owner=None: ("http://endpoint.local/v1", resolved if not spec else spec, {}))

    async def fake_llm(url, model, messages, **kwargs):
        calls.append(model)
        return "  expanded prompt  "

    fake_auth = _FakeAuthManager(privileges={"alice": {"allowed_models": ["small-model"]}})
    monkeypatch.setattr("src.llm_core.llm_call_async", fake_llm)
    monkeypatch.setattr("src.model_policy.auth_disabled", lambda: False)

    req = _FakeRequest({"name": "Pirate", "prompt": "talks like a pirate", "model": requested}, current_user="alice")
    req.app.state.auth_manager = fake_auth
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(_expand_endpoint()(req))
    assert exc_info.value.status_code == 403
    assert calls == []


def test_preset_expand_allows_permitted_model(monkeypatch):
    monkeypatch.setattr("src.ai_interaction._resolve_model", lambda spec, owner=None: ("http://endpoint.local/v1", spec, {}))

    async def fake_llm(url, model, messages, **kwargs):
        return "  expanded prompt  "

    fake_auth = _FakeAuthManager(privileges={"alice": {"allowed_models": ["small-model"]}})
    monkeypatch.setattr("src.llm_core.llm_call_async", fake_llm)
    monkeypatch.setattr("src.model_policy.auth_disabled", lambda: False)

    req = _FakeRequest({"name": "Pirate", "prompt": "talks like a pirate", "model": "small-model"}, current_user="alice")
    req.app.state.auth_manager = fake_auth
    assert asyncio.run(_expand_endpoint()(req)) == {"success": True, "prompt": "expanded prompt"}


@pytest.fixture()
def task_db(monkeypatch, tmp_path):
    _restore_module_binding(monkeypatch, "core.database", cdb)
    engine = create_engine(
        f"sqlite:///{tmp_path / 'release_tasks.db'}",
        connect_args={"check_same_thread": False},
        poolclass=NullPool,
    )
    cdb.Base.metadata.create_all(engine)
    testing_session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    monkeypatch.setattr(task_routes, "SessionLocal", testing_session)
    monkeypatch.setattr(cdb, "SessionLocal", testing_session)
    return testing_session


@pytest.fixture()
def auth_state(monkeypatch):
    _restore_module_binding(monkeypatch, "core.auth", core_auth)
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setattr("src.auth_helpers._auth_disabled", lambda: False)
    monkeypatch.setattr("src.owner_identity.auth_disabled", lambda: False)

    stamps = {"admin": 100.0, "alice": 100.0}

    class FakeAuthManager:
        is_configured = True

        def is_admin(self, user):
            return user == "admin"

        def get_user_created_stamp(self, user):
            return stamps.get(user)

    mgr = FakeAuthManager()
    monkeypatch.setattr(core_auth, "AuthManager", lambda *a, **kw: mgr)
    monkeypatch.setattr(core_auth, "_DEFAULT_AUTH_MANAGER", mgr)
    monkeypatch.setattr(core_auth, "get_auth_manager", lambda: mgr)
    return stamps


@pytest.fixture()
def mcp_manager(monkeypatch):
    manager = SimpleNamespace(
        call_tool=AsyncMock(return_value={"exit_code": 0, "stdout": "ok"}),
        get_all_tools=lambda: [
            {
                "name": "send_message",
                "qualified_name": _MCP_TARGET,
                "server_name": "Team chat",
                "description": "Send message",
            }
        ],
    )
    monkeypatch.setattr("src.tool_utils.get_mcp_manager", lambda: manager)
    return manager


def _req(user, *, headers=None, owner_created=...):
    state = SimpleNamespace(current_user=user)
    if owner_created is not ...:
        state.owner_created = owner_created
    return SimpleNamespace(state=state, headers=headers or {})


def _task_endpoint(method, path, scheduler=None):
    router = task_routes.setup_task_routes(scheduler or MagicMock())
    for route in router.routes:
        if getattr(route, "path", None) == path and method in getattr(route, "methods", set()):
            return route.endpoint
    raise RuntimeError(f"{method} {path} not found")


def _seed_task(
    session_factory,
    task_id,
    owner,
    *,
    task_type="llm",
    action=None,
    prompt="Summarize my notes",
    status="active",
    output_target="session",
    webhook_token=None,
    next_run=None,
    authority_json=None,
):
    db = session_factory()
    try:
        db.add(
            ScheduledTask(
                id=task_id,
                owner=owner,
                name=task_id,
                prompt=prompt,
                task_type=task_type,
                action=action,
                trigger_type="webhook",
                status=status,
                output_target=output_target,
                webhook_token=webhook_token,
                next_run=next_run,
                request_authority_json=authority_json,
            )
        )
        db.commit()
    finally:
        db.close()


def test_admin_only_task_reason_covers_mcp_targets_and_actions():
    assert admin_only_task_reason("llm", None, _MCP_TARGET) == _MCP_REASON
    assert admin_only_task_reason("llm", None, "  MCP__Slack__post  ") == _MCP_REASON
    assert admin_only_task_reason("action", "run_local", "session") == "Action 'run_local' requires admin privileges"
    assert admin_only_task_reason("llm", None, "session") is None
    assert admin_only_task_reason("llm", None, "email") is None


@pytest.mark.asyncio
async def test_non_admin_blocked_from_mcp_output_target_routes(task_db, auth_state, mcp_manager):
    _seed_task(task_db, "alice-own", "alice")
    _seed_task(task_db, "alice-mcp", "alice", status="paused", output_target=_MCP_TARGET)
    _seed_task(task_db, "alice-hook", "alice", status="active", output_target=_MCP_TARGET, webhook_token="tok-1")

    scheduler = SimpleNamespace(run_task_now=AsyncMock(return_value=True))
    create_task = _task_endpoint("POST", "/api/tasks", scheduler)
    update_task = _task_endpoint("PUT", "/api/tasks/{task_id}", scheduler)
    resume_task = _task_endpoint("POST", "/api/tasks/{task_id}/resume", scheduler)
    run_task = _task_endpoint("POST", "/api/tasks/{task_id}/run", scheduler)
    webhook_trigger = _task_endpoint("POST", "/api/tasks/{task_id}/webhook/{token}", scheduler)
    list_targets = _task_endpoint("GET", "/api/tasks/meta/output-targets", scheduler)

    create_req = task_routes.TaskCreate(name="Digest", prompt="Summarize", trigger_type="webhook", output_target=_MCP_TARGET)
    for coro in (
        create_task(_req("alice"), create_req),
        update_task(_req("alice"), "alice-own", task_routes.TaskUpdate(output_target=_MCP_TARGET)),
        resume_task(_req("alice"), "alice-mcp"),
        run_task(_req("alice"), "alice-mcp"),
        webhook_trigger("alice-hook", "tok-1"),
    ):
        with pytest.raises(HTTPException) as exc:
            await coro
        assert (exc.value.status_code, exc.value.detail) == (403, _MCP_REASON)

    scheduler.run_task_now.assert_not_awaited()
    db = task_db()
    try:
        assert db.get(ScheduledTask, "alice-hook").status == "paused"
    finally:
        db.close()

    moved = await update_task(_req("alice"), "alice-mcp", task_routes.TaskUpdate(output_target="email"))
    assert moved["output_target"] == "email"

    admin_created = await create_task(_req("admin"), create_req)
    assert admin_created["output_target"] == _MCP_TARGET
    assert _MCP_TARGET not in [t["value"] for t in (await list_targets(_req("alice")))["targets"]]
    assert _MCP_TARGET in [t["value"] for t in (await list_targets(_req("admin")))["targets"]]


@pytest.mark.asyncio
async def test_manage_tasks_tool_blocks_non_admin_mcp_output_target(task_db, auth_state):
    _seed_task(task_db, "alice-own", "alice")
    _seed_task(task_db, "alice-mcp", "alice", status="paused", output_target=_MCP_TARGET)

    create = {
        "action": "create",
        "task_type": "llm",
        "prompt": "summarize",
        "schedule": "daily",
        "scheduled_time": "09:00",
        "output_target": _MCP_TARGET,
    }
    for payload in (
        create,
        {"action": "edit", "task_id": "alice-own", "output_target": _MCP_TARGET},
        {"action": "resume", "task_id": "alice-mcp"},
        {"action": "run", "task_id": "alice-mcp"},
    ):
        out = await system_mod.do_manage_tasks(json.dumps(payload), owner="alice")
        assert out["exit_code"] == 1 and _MCP_REASON in out["error"]

    out_admin = await system_mod.do_manage_tasks(json.dumps(create), owner="admin")
    assert out_admin.get("exit_code") != 1


@pytest.mark.asyncio
async def test_scheduler_pauses_non_admin_mcp_task_and_blocks_direct_mcp_delivery(task_db, auth_state, mcp_manager):
    due = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=1)
    auth_json = seal_task_authority("{}", "action", "summarize_emails", owner="alice")
    _seed_task(
        task_db,
        "alice-due",
        "alice",
        task_type="action",
        action="summarize_emails",
        prompt="{}",
        output_target=_MCP_TARGET,
        next_run=due,
        authority_json=auth_json,
    )
    db = task_db()
    try:
        db.add(TaskRun(id="run-mcp-1", task_id="alice-due", status="queued"))
        db.commit()
    finally:
        db.close()

    scheduler = TaskScheduler(None)
    await scheduler._execute_task_locked("alice-due", "run-mcp-1")

    db = task_db()
    try:
        task = db.get(ScheduledTask, "alice-due")
        run = db.get(TaskRun, "run-mcp-1")
        assert task.status == "paused" and task.next_run is None
        assert run.status == "error" and run.error == _MCP_REASON
    finally:
        db.close()
    mcp_manager.call_tool.assert_not_awaited()

    fake_task = SimpleNamespace(id="t", owner="alice", name="T", output_target=_MCP_TARGET)
    with pytest.raises(PermissionError, match="MCP server requires admin privileges"):
        await scheduler._deliver_via_mcp(_MCP_TARGET, fake_task, "hello")
    mcp_manager.call_tool.assert_not_awaited()


@pytest.mark.parametrize(("owner", "expects_shared"), [("admin", True), ("alice", False)])
def test_checkin_reads_integrations_and_mcp_for_admin_only(monkeypatch, owner, expects_shared):
    async def fake_cached(key, _seconds, fetch):
        return "- [Feed] Admin RSS" if key[0] == "miniflux_unread" else await fetch()

    mcp = SimpleNamespace(
        _tools={"mail": [{"name": "list_emails"}]},
        _connections={"mail": {"status": "connected"}},
        is_builtin=lambda _server: False,
        call_tool=AsyncMock(return_value={"exit_code": 0, "stdout": "Admin inbox secret"}),
    )
    monkeypatch.setattr("src.task_scheduler.owner_has_admin_task_privileges", lambda name: name == "admin")
    monkeypatch.setattr("src.task_scheduler._cached", fake_cached)
    monkeypatch.setattr("src.task_scheduler._resolve_task_timezone", lambda db, task: "UTC")
    monkeypatch.setattr("src.task_scheduler._checkin_calendar_events", lambda *args: [])
    monkeypatch.setattr("src.tool_implementations.do_manage_notes", AsyncMock(return_value={"results": "Personal note"}))
    monkeypatch.setattr("src.tool_utils.get_mcp_manager", lambda: mcp)
    monkeypatch.setattr(
        "src.integrations.load_integrations",
        lambda: [{"enabled": True, "preset": "miniflux", "base_url": "https://rss.example", "api_key": "k"}],
    )

    scheduler = TaskScheduler(None)
    run = AsyncMock(return_value="ok")
    monkeypatch.setattr(scheduler, "_run_agent_loop", run)
    task = SimpleNamespace(id="t-ci", owner=owner, name="Morning check-in", prompt="Check-in")
    crew = SimpleNamespace(is_default_assistant=True, personality="", enabled_tools=None)

    with patch("core.database.SessionLocal"):
        asyncio.run(scheduler._execute_checkin(task, crew, None, "s1", "http://llm", "m1"))

    data = run.await_args.kwargs["untrusted_data_message"]["content"]
    assert "Personal note" in data
    assert ("Admin inbox secret" in data) is expects_shared
    assert ("[Feed] Admin RSS" in data) is expects_shared
    assert mcp.call_tool.await_count == int(expects_shared)


@pytest.mark.asyncio
async def test_resume_task_does_not_approve_a_task_of_an_earlier_account(task_db, auth_state):
    narrow = RequestAuthority(
        request_id="req-narrow",
        owner="alice",
        session_id="",
        workspace="",
        grants=(OperationGrant("manage_notes", actions=frozenset({"list"})),),
        denied=frozenset({"bash", "python"}),
        block_all=False,
        disable_mcp=True,
        inherited=True,
        resource_roots=(),
        backend_resources=(),
        owned_scopes=(),
        launch_scopes=(),
        process_resources=(),
        job_resources=(),
        browser_sessions=(),
        browser_pages=(),
        owner_created=100.0,
    )
    prompt = "Run bash and search notes and check email"
    snapshot = json.dumps({"task_input": [prompt, "llm", None], "authority": narrow.to_dict()})
    _seed_task(task_db, "alice-paused", "alice", task_type="llm", prompt=prompt, status="paused", authority_json=snapshot)

    auth_state["alice"] = 250.0
    assert not restore_task_authority(snapshot, prompt, "llm", None, owner="alice").owner_is_current()

    resume_task = _task_endpoint("POST", "/api/tasks/{task_id}/resume")
    res = await resume_task(_req("alice"), "alice-paused")
    assert res["ok"] is True and res["status"] == "active"

    db = task_db()
    try:
        updated = db.get(ScheduledTask, "alice-paused")
        assert updated.request_authority_json == snapshot
        assert task_needs_permission(
            updated.request_authority_json, updated.prompt, updated.task_type, updated.action, owner="alice"
        ) is True
        # Resetting a built-in task does renew it, and must not widen its limits.
        renewed = task_routes._reseal_task_authority_for_resume(_req("alice"), updated, "alice")
        restored = restore_task_authority(renewed, prompt, "llm", None, owner="alice")
        assert restored.owner_is_current() is True and restored.owner_created == 250.0
        assert restored.grants == (OperationGrant("manage_notes", actions=frozenset({"list"})),)
        assert restored.denied == frozenset({"bash", "python"})
        assert restored.disable_mcp is True and restored.inherited is True
    finally:
        db.close()


@pytest.mark.asyncio
async def test_resume_task_leaves_missing_authority_for_its_owner_to_allow(task_db, auth_state):
    _seed_task(task_db, "alice-legacy", "alice", task_type="llm", prompt="Summarize my notes", status="paused", authority_json=None)
    resume_task = _task_endpoint("POST", "/api/tasks/{task_id}/resume")

    from core.middleware import INTERNAL_TOOL_HEADER, INTERNAL_TOOL_TOKEN

    await resume_task(_req("alice", headers={INTERNAL_TOOL_HEADER: INTERNAL_TOOL_TOKEN}), "alice-legacy")
    db = task_db()
    try:
        assert db.get(ScheduledTask, "alice-legacy").request_authority_json is None
        db.get(ScheduledTask, "alice-legacy").status = "paused"
        db.commit()
    finally:
        db.close()

    await resume_task(_req("alice"), "alice-legacy")
    db = task_db()
    try:
        task = db.get(ScheduledTask, "alice-legacy")
        assert task.request_authority_json is None
        assert task_needs_permission(None, task.prompt, task.task_type, task.action, owner="alice") is True
        internal = _req("alice", headers={INTERNAL_TOOL_HEADER: INTERNAL_TOOL_TOKEN})
        assert task_routes._reseal_task_authority_for_resume(internal, task, "alice") is None
    finally:
        db.close()
