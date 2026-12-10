"""Account deletion removes the deleted owner's upload bytes, not only rows.

Regression for the S1 review finding: ``purge_owner_entries`` dropped the
owner's ``uploads.json`` rows but left the files on disk, where they became
ownerless bytes still readable by an admin. Files that something else still
references (another index row, or durable data that survives the deletion)
must stay.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.auth import AuthManager
from core.database import Base, Document
from src.upload_handler import UploadCleanupSafetyError, UploadHandler, _build_upload_id


def _make_handler(tmp_path: Path) -> UploadHandler:
    base_dir = tmp_path / "base"
    upload_dir = tmp_path / "uploads"
    base_dir.mkdir()
    upload_dir.mkdir()
    return UploadHandler(base_dir=str(base_dir), upload_dir=str(upload_dir))


def _add_upload(handler: UploadHandler, key: str, owner, *, name: str = "f.txt", path: Path | None = None) -> dict:
    upload_id = _build_upload_id(name)
    file_path = path or Path(handler.upload_dir) / upload_id
    if not file_path.exists():
        file_path.write_bytes(b"bytes of " + key.encode())
    uploads_db = Path(handler.upload_dir) / "uploads.json"
    with handler._index_transaction():
        index = handler._load_upload_index(fail_on_error=True) if uploads_db.exists() else {}
        index[key] = {
            "id": upload_id,
            "path": str(file_path),
            "owner": owner,
            "hash": f"hash-{key}",
            "checksum_sha256": f"hash-{key}",
        }
        handler._atomic_write_json(str(uploads_db), index, sync_backup=True)
    return index[key]


def test_purge_owner_entries_unlinks_owned_files_before_forgetting_index_rows(tmp_path):
    handler = _make_handler(tmp_path)
    a1 = _add_upload(handler, "alice:h1", "alice")
    a2 = _add_upload(handler, "Alice:h2", " Alice ")
    b1 = _add_upload(handler, "bob:h3", "bob")
    shared = _add_upload(handler, "h4", None)

    removed = handler.purge_owner_entries(
        "alice", referenced_upload_ids=set(), referenced_upload_hashes=set()
    )

    assert removed == 2
    assert not Path(a1["path"]).exists(), "deleted owner's upload bytes survived the purge"
    assert not Path(a2["path"]).exists(), "deleted owner's upload bytes survived the purge"
    assert Path(b1["path"]).exists()
    assert Path(shared["path"]).exists()
    live = json.loads((Path(handler.upload_dir) / "uploads.json").read_text(encoding="utf-8"))
    assert set(live) == {"bob:h3", "h4"}


def test_purge_owner_entries_keeps_files_still_referenced(tmp_path):
    handler = _make_handler(tmp_path)
    shared_path = Path(handler.upload_dir) / _build_upload_id("shared.png")
    a_shared = _add_upload(handler, "alice:h1", "alice", path=shared_path)
    _add_upload(handler, "bob:h1", "bob", path=shared_path)
    a_by_id = _add_upload(handler, "alice:h2", "alice")
    a_by_hash = _add_upload(handler, "alice:h3", "alice")
    a_plain = _add_upload(handler, "alice:h4", "alice")

    handler.purge_owner_entries(
        "alice",
        referenced_upload_ids={a_by_id["id"]},
        referenced_upload_hashes={a_by_hash["hash"]},
    )

    assert Path(a_shared["path"]).exists(), "file still indexed for bob was unlinked"
    assert Path(a_by_id["path"]).exists(), "file referenced by surviving data was unlinked"
    assert Path(a_by_hash["path"]).exists(), "file referenced by hash was unlinked"
    assert not Path(a_plain["path"]).exists()


def test_purge_owner_entries_without_reference_snapshot_keeps_files(tmp_path):
    handler = _make_handler(tmp_path)
    a1 = _add_upload(handler, "alice:h1", "alice")

    assert handler.purge_owner_entries("alice") == 1
    assert Path(a1["path"]).exists()


def test_purge_owner_entries_never_unlinks_outside_upload_dir(tmp_path):
    handler = _make_handler(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"not an upload")
    _add_upload(handler, "alice:h1", "alice", path=outside)
    link_target = tmp_path / "target.txt"
    link_target.write_bytes(b"symlink target")
    link = Path(handler.upload_dir) / _build_upload_id("link.txt")
    link.symlink_to(link_target)
    _add_upload(handler, "alice:h2", "alice", path=link)

    with pytest.raises(UploadCleanupSafetyError, match="confined"):
        handler.purge_owner_entries(
            "alice", referenced_upload_ids=set(), referenced_upload_hashes=set()
        )

    assert outside.exists()
    assert link.is_symlink()
    assert link_target.exists()
    retained = json.loads(
        (Path(handler.upload_dir) / "uploads.json").read_text(encoding="utf-8")
    )
    assert {"alice:h1", "alice:h2"}.issubset(retained)


def test_purge_owner_entries_unlinks_in_root_symlink_without_following_target(tmp_path):
    handler = _make_handler(tmp_path)
    link_target = tmp_path / "target.txt"
    link_target.write_bytes(b"symlink target")
    link = Path(handler.upload_dir) / _build_upload_id("link.txt")
    link.symlink_to(link_target)
    _add_upload(handler, "alice:h1", "alice", path=link)

    assert handler.purge_owner_entries(
        "alice", referenced_upload_ids=set(), referenced_upload_hashes=set()
    ) == 1

    assert not link.exists() and not link.is_symlink()
    assert link_target.exists()


def test_purge_owner_entries_unlink_failure_preserves_retry_metadata(tmp_path, monkeypatch):
    handler = _make_handler(tmp_path)
    own = _add_upload(handler, "alice:h1", "alice")
    real_unlink = os.unlink

    def _refuse(path):
        if os.path.normcase(str(path)) == os.path.normcase(own["path"]):
            raise PermissionError("fixture unlink refusal")
        return real_unlink(path)

    monkeypatch.setattr(os, "unlink", _refuse)
    with pytest.raises(PermissionError, match="fixture unlink refusal"):
        handler.purge_owner_entries(
            "alice", referenced_upload_ids=set(), referenced_upload_hashes=set()
        )

    assert Path(own["path"]).exists()
    for name in ("uploads.json", "uploads.json.bak"):
        saved = json.loads((Path(handler.upload_dir) / name).read_text(encoding="utf-8"))
        assert "alice:h1" in saved


def test_purge_owner_entries_interruption_is_restart_retryable(tmp_path, monkeypatch):
    handler = _make_handler(tmp_path)
    first = _add_upload(handler, "alice:h1", "alice")
    second = _add_upload(handler, "alice:h2", "alice")
    real_unlink = os.unlink
    calls = 0

    def _interrupt_second(path):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise InterruptedError("fixture interruption")
        return real_unlink(path)

    monkeypatch.setattr(os, "unlink", _interrupt_second)
    with pytest.raises(InterruptedError, match="fixture interruption"):
        handler.purge_owner_entries(
            "alice", referenced_upload_ids=set(), referenced_upload_hashes=set()
        )

    assert not Path(first["path"]).exists()
    assert Path(second["path"]).exists()
    retained = json.loads(
        (Path(handler.upload_dir) / "uploads.json").read_text(encoding="utf-8")
    )
    assert {"alice:h1", "alice:h2"}.issubset(retained)

    monkeypatch.setattr(os, "unlink", real_unlink)
    restarted = UploadHandler(
        base_dir=handler.base_dir,
        upload_dir=handler.upload_dir,
    )
    assert restarted.purge_owner_entries(
        "alice", referenced_upload_ids=set(), referenced_upload_hashes=set()
    ) == 2
    assert not Path(second["path"]).exists()
    assert restarted.purge_owner_entries(
        "alice", referenced_upload_ids=set(), referenced_upload_hashes=set()
    ) == 0


def _make_db(tmp_path: Path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'acct_delete_uploads.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    monkeypatch.setattr("core.database.SessionLocal", factory)
    monkeypatch.setattr("routes.upload_routes.SessionLocal", factory)
    monkeypatch.setattr("routes.prefs_routes.PREFS_FILE", str(tmp_path / "prefs.json"))
    monkeypatch.setattr("routes.auth_routes.DEEP_RESEARCH_DIR", str(tmp_path / "deep_research"))
    monkeypatch.setattr("routes.auth_routes.MEMORY_FILE", str(tmp_path / "memory.json"))
    monkeypatch.setattr("routes.email.email_helpers.SCHEDULED_DB", str(tmp_path / "scheduled.db"))
    return factory


def _make_client(tmp_path: Path, handler: UploadHandler):
    from routes import auth_routes as auth_routes_mod
    from types import SimpleNamespace

    mgr = AuthManager(str(tmp_path / "auth.json"))
    mgr.setup("admin", "AdminPass12345!")
    mgr.create_user("alice", "AlicePass12345!", is_admin=False)
    app = FastAPI()
    app.state.auth_manager = mgr
    app.state.session_manager = SimpleNamespace(sessions={})
    app.state.upload_handler = handler
    app.state.invalidate_token_cache = lambda: None
    app.include_router(auth_routes_mod.setup_auth_routes(mgr))
    client = TestClient(app)
    token = mgr.create_session_trusted("admin")
    client.cookies.set("odysseus_session", token)
    return client, mgr


def test_delete_account_removes_upload_files_but_keeps_referenced_ones(tmp_path, monkeypatch):
    factory = _make_db(tmp_path, monkeypatch)
    handler = _make_handler(tmp_path)
    own = _add_upload(handler, "alice:h1", "alice")
    own_doc_ref = _add_upload(handler, "alice:h2", "alice")
    shared_ref = _add_upload(handler, "alice:h3", "alice")
    bob = _add_upload(handler, "bob:h4", "bob")

    db = factory()
    try:
        # Alice's own document goes with the account; a shared (null-owner)
        # document survives and still points at one of her uploads.
        db.add(Document(id="d-alice", title="a", owner="alice",
                        current_content=f"/api/upload/{own_doc_ref['id']}"))
        db.add(Document(id="d-shared", title="s", owner=None,
                        current_content=f"/api/upload/{shared_ref['id']}"))
        db.commit()
    finally:
        db.close()

    client, mgr = _make_client(tmp_path, handler)
    resp = client.request("DELETE", "/api/auth/users", json={"username": "alice"})

    assert resp.status_code == 200, resp.text
    assert not Path(own["path"]).exists(), "upload bytes survived account deletion"
    assert not Path(own_doc_ref["path"]).exists(), "file referenced only by the deleted account's data survived"
    assert Path(shared_ref["path"]).exists(), "file referenced by surviving shared data was unlinked"
    assert Path(bob["path"]).exists()
    assert "alice" not in mgr.deleting_users


def test_delete_account_reference_scan_failure_keeps_rows_files_and_tombstone(tmp_path, monkeypatch):
    _make_db(tmp_path, monkeypatch)
    handler = _make_handler(tmp_path)
    own = _add_upload(handler, "alice:h1", "alice")

    def _broken_scan():
        raise ValueError("chat message metadata must be a JSON object")

    monkeypatch.setattr("routes.upload_routes._collect_persisted_upload_references", _broken_scan)
    client, mgr = _make_client(tmp_path, handler)
    resp = client.request("DELETE", "/api/auth/users", json={"username": "alice"})

    assert resp.status_code == 500
    assert "uploads" in resp.json()["detail"].lower()
    assert "alice" in mgr.deleting_users
    assert Path(own["path"]).exists()
    live = json.loads((Path(handler.upload_dir) / "uploads.json").read_text(encoding="utf-8"))
    assert "alice:h1" in live, "rows purged without the files: a retry could no longer find them"

    monkeypatch.undo()
    _make_db(tmp_path, monkeypatch)
    retry = client.request("DELETE", "/api/auth/users", json={"username": "alice"})
    assert retry.status_code == 200, retry.text
    assert not Path(own["path"]).exists()
    assert "alice" not in mgr.deleting_users


def test_delete_account_unlink_failure_is_reported_and_retryable(tmp_path, monkeypatch):
    _make_db(tmp_path, monkeypatch)
    handler = _make_handler(tmp_path)
    own = _add_upload(handler, "alice:h1", "alice")
    real_unlink = os.unlink

    def _refuse(path):
        if os.path.normcase(str(path)) == os.path.normcase(own["path"]):
            raise PermissionError("fixture unlink refusal")
        return real_unlink(path)

    monkeypatch.setattr(os, "unlink", _refuse)
    client, mgr = _make_client(tmp_path, handler)
    failed = client.request("DELETE", "/api/auth/users", json={"username": "alice"})

    assert failed.status_code == 500
    assert "uploads" in failed.json()["detail"].lower()
    assert "alice" in mgr.deleting_users
    assert Path(own["path"]).exists()
    retained = json.loads(
        (Path(handler.upload_dir) / "uploads.json").read_text(encoding="utf-8")
    )
    assert "alice:h1" in retained

    monkeypatch.setattr(os, "unlink", real_unlink)
    retry = client.request("DELETE", "/api/auth/users", json={"username": "alice"})
    assert retry.status_code == 200, retry.text
    assert not Path(own["path"]).exists()
    assert "alice" not in mgr.deleting_users
