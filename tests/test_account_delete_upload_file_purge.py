"""Account deletion removes the deleted owner's upload bytes, not only rows.

Regression for the S1 review finding: ``purge_owner_entries`` dropped the
owner's ``uploads.json`` rows but left the files on disk, where they became
ownerless bytes still readable by an admin. Files that something else still
references (another index row, or durable data that survives the deletion)
must stay.
"""

from __future__ import annotations

import hashlib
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
    upload_id = path.name if path is not None and handler.validate_upload_id(path.name) else _build_upload_id(name)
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
    outside = tmp_path / _build_upload_id("outside.txt")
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

    def _refuse(path, *args, **kwargs):
        if os.path.basename(str(path)) == Path(own["path"]).name:
            raise PermissionError("fixture unlink refusal")
        return real_unlink(path, *args, **kwargs)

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

    def _interrupt_second(path, *args, **kwargs):
        nonlocal calls
        if os.path.basename(str(path)) in {Path(first["path"]).name, Path(second["path"]).name}:
            calls += 1
            if calls == 2:
                raise InterruptedError("fixture interruption")
        return real_unlink(path, *args, **kwargs)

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

    def _refuse(path, *args, **kwargs):
        if os.path.basename(str(path)) == Path(own["path"]).name:
            raise PermissionError("fixture unlink refusal")
        return real_unlink(path, *args, **kwargs)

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

def _index_row(handler, key, uid, path, owner="alice", *, backup_only=False, digest=None):
    index = Path(handler.upload_dir) / "uploads.json"
    if backup_only:
        index = index.with_name("uploads.json.bak")
    rows = json.loads(index.read_text()) if index.exists() else {}
    path = Path(path)
    if digest is None and path.is_file() and not path.is_symlink():
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    row = {"id": uid, "owner": owner, "path": str(path), "hash": digest or f"fixture-{key}"}
    rows[key] = row
    if backup_only:
        index.write_text(json.dumps(rows))
    else:
        handler._atomic_write_json(str(index), rows, sync_backup=True)
    return row


@pytest.mark.parametrize("suffix", [".jpg-1", ".v1_final", ".-", "." + "a" * 222, ""])
def test_account_purge_historical_id_without_relaxing_public_validator(tmp_path, suffix):
    handler = _make_handler(tmp_path)
    uid = "a" * 32 + suffix
    path = Path(handler.upload_dir) / uid
    path.write_bytes(b"old upload")
    _index_row(handler, "alice:legacy", uid, path)
    canonical_before = handler.validate_upload_id(uid)
    assert canonical_before is ("-" not in suffix and "_" not in suffix)
    assert handler.purge_owner_entries("alice", referenced_upload_ids=set(), referenced_upload_hashes=set()) == 1
    assert not path.exists()
    assert handler.validate_upload_id(uid) == canonical_before


def test_delete_account_legacy_reference_in_surviving_document(tmp_path, monkeypatch):
    factory = _make_db(tmp_path, monkeypatch)
    handler = _make_handler(tmp_path)
    uid = "a" * 32 + ".v1_final"
    path = Path(handler.upload_dir) / uid
    path.write_bytes(b"shared historical upload")
    _index_row(handler, "alice:legacy", uid, path)
    with factory() as db:
        db.add(Document(id="shared", title="shared", owner=None, current_content=f"/api/upload/{uid}"))
        db.commit()
    with _make_client(tmp_path, handler)[0] as client:
        response = client.request("DELETE", "/api/auth/users", json={"username": "alice"})
    assert response.status_code == 200, response.text
    assert path.exists()


def test_purge_owner_never_follows_symlinked_parent(tmp_path):
    handler = _make_handler(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "target"
    target.write_bytes(b"not an upload")
    uid = _build_upload_id("file.txt")
    link = outside / uid
    link.symlink_to(target)
    alias = Path(handler.upload_dir) / "alias"
    alias.symlink_to(outside, target_is_directory=True)
    _index_row(handler, "alice:unsafe", uid, alias / uid)
    with pytest.raises(UploadCleanupSafetyError):
        handler.purge_owner_entries("alice", referenced_upload_ids=set(), referenced_upload_hashes=set())
    assert link.is_symlink() and target.exists()
    for name in ("uploads.json", "uploads.json.bak"):
        assert "alice:unsafe" in json.loads((Path(handler.upload_dir) / name).read_text())


def test_purge_owner_resolves_stale_historical_path(tmp_path):
    handler = _make_handler(tmp_path)
    uid = _build_upload_id("file.txt")
    actual = Path(handler.get_upload_dir()) / uid
    actual.write_bytes(b"relocated upload")
    _index_row(handler, "alice:stale", uid, tmp_path / "previous-mount" / uid,
               digest=hashlib.sha256(actual.read_bytes()).hexdigest())
    assert handler.purge_owner_entries("alice", referenced_upload_ids=set(), referenced_upload_hashes=set()) == 1
    assert not actual.exists()


def test_purge_owner_ambiguous_stale_path_retains_obligation(tmp_path):
    handler = _make_handler(tmp_path)
    uid = _build_upload_id("file.txt")
    first = Path(handler.upload_dir) / uid
    second = Path(handler.get_upload_dir()) / uid
    for path in (first, second):
        path.write_bytes(b"ambiguous upload")
    _index_row(handler, "alice:ambiguous", uid, tmp_path / "previous-mount" / uid)
    with pytest.raises(UploadCleanupSafetyError):
        handler.purge_owner_entries("alice", referenced_upload_ids=set(), referenced_upload_hashes=set())
    assert first.exists() and second.exists()
    assert "alice:ambiguous" in json.loads((Path(handler.upload_dir) / "uploads.json").read_text())


def test_purge_owner_mismatched_identity_does_not_unlink(tmp_path):
    handler = _make_handler(tmp_path)
    uid = _build_upload_id("file.txt")
    victim = Path(handler.upload_dir) / _build_upload_id("other.txt")
    victim.write_bytes(b"unrelated file")
    _index_row(handler, "alice:invalid", uid, victim)
    with pytest.raises(UploadCleanupSafetyError):
        handler.purge_owner_entries("alice", referenced_upload_ids=set(), referenced_upload_hashes=set())
    assert victim.exists()


def test_delete_account_without_owned_uploads_skips_unrelated_scan(tmp_path, monkeypatch):
    _make_db(tmp_path, monkeypatch)
    handler = _make_handler(tmp_path)
    other = _add_upload(handler, "bob:h1", "bob")

    def unexpected_scan():
        raise AssertionError("unnecessary global reference scan")

    monkeypatch.setattr("routes.upload_routes._collect_persisted_upload_references", unexpected_scan)
    client, mgr = _make_client(tmp_path, handler)
    with client:
        response = client.request("DELETE", "/api/auth/users", json={"username": "alice"})
    assert response.status_code == 200, response.text
    assert "alice" not in mgr.deleting_users
    assert Path(other["path"]).exists()


def test_delete_account_backup_only_obligation_is_not_discarded(tmp_path, monkeypatch):
    _make_db(tmp_path, monkeypatch)
    handler = _make_handler(tmp_path)
    other = _add_upload(handler, "bob:h1", "bob")
    uid = _build_upload_id("old.txt")
    path = Path(handler.upload_dir) / uid
    path.write_bytes(b"old private upload")
    _index_row(handler, "alice:old", uid, path, backup_only=True)
    client, mgr = _make_client(tmp_path, handler)
    with client:
        response = client.request("DELETE", "/api/auth/users", json={"username": "alice"})
    assert response.status_code == 200, response.text
    assert not path.exists() and Path(other["path"]).exists()
    assert "alice" not in mgr.deleting_users


@pytest.mark.asyncio
async def test_delete_account_reference_scan_does_not_block_request_loop(tmp_path, monkeypatch):
    import asyncio
    import threading
    import httpx

    _make_db(tmp_path, monkeypatch)
    handler = _make_handler(tmp_path)
    _add_upload(handler, "alice:h1", "alice")
    loop_thread = threading.get_ident()
    started = threading.Event()
    release = threading.Event()
    scan_threads = []

    def paused_scan():
        scan_threads.append(threading.get_ident())
        started.set()
        if not release.wait(2):
            raise RuntimeError("event loop blocked by reference scan")
        return set(), set()

    monkeypatch.setattr("routes.upload_routes._collect_persisted_upload_references", paused_scan)
    client, mgr = _make_client(tmp_path, handler)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=client.app),
                                 base_url="http://testserver", cookies=dict(client.cookies)) as ac:
        task = asyncio.create_task(ac.request("DELETE", "/api/auth/users", json={"username": "alice"}))
        try:
            async with asyncio.timeout(5):
                while not started.is_set():
                    await asyncio.sleep(.01)
                release.set()
                response = await task
        finally:
            release.set()
            await task
            client.close()
    assert response.status_code == 200, response.text
    assert scan_threads and scan_threads[0] != loop_thread
    assert "alice" not in mgr.deleting_users

def test_backup_only_obligation_survives_unrelated_backup_replacement(tmp_path):
    handler = _make_handler(tmp_path)
    other = _add_upload(handler, "bob:h1", "bob")
    uid = _build_upload_id("old.txt")
    path = Path(handler.upload_dir) / uid
    path.write_bytes(b"old private upload")
    _index_row(handler, "alice:old", uid, path, backup_only=True)

    def interrupted_scan():
        _add_upload(handler, "bob:h2", "bob")  # Replaces the old backup.
        raise RuntimeError("interrupted reference scan")

    with pytest.raises(RuntimeError, match="interrupted reference scan"):
        handler.purge_owner_entries("alice", reference_collector=interrupted_scan)
    assert path.exists()
    journals = list((Path(handler.upload_dir) / ".deletion-recovery").glob("*.json"))
    assert len(journals) == 1
    assert json.loads(journals[0].read_text())["obligations"][0]["row"]["id"] == uid
    restarted = UploadHandler(handler.base_dir, handler.upload_dir)
    assert restarted.purge_owner_entries("alice", reference_collector=lambda: (set(), set())) == 1
    assert not path.exists() and Path(other["path"]).exists()
    assert not journals[0].exists()


def test_relocated_path_journal_survives_failure_after_unlink(tmp_path, monkeypatch):
    handler = _make_handler(tmp_path)
    uid = _build_upload_id("old.txt")
    actual = Path(handler.get_upload_dir()) / uid
    actual.write_bytes(b"relocated upload")
    stale = tmp_path / "old-mount" / uid
    _index_row(handler, "alice:old", uid, stale, digest=hashlib.sha256(actual.read_bytes()).hexdigest())
    original = handler._atomic_write_json

    def interrupt(path, data, **kwargs):
        if str(path).endswith("uploads.json") and kwargs.get("sync_backup"):
            raise InterruptedError("fixture index commit interruption")
        return original(path, data, **kwargs)

    monkeypatch.setattr(handler, "_atomic_write_json", interrupt)
    with pytest.raises(InterruptedError):
        handler.purge_owner_entries("alice", reference_collector=lambda: (set(), set()))
    assert not actual.exists()
    assert json.loads((Path(handler.upload_dir) / "uploads.json").read_text())["alice:old"]["path"] == str(stale)
    journal = next((Path(handler.upload_dir) / ".deletion-recovery").glob("*.json"))
    entry = json.loads(journal.read_text())["obligations"][0]
    assert entry["original_path"] == str(stale)
    assert entry["row"]["path"] == str(actual)
    restarted = UploadHandler(handler.base_dir, handler.upload_dir)
    assert restarted.purge_owner_entries("alice", reference_collector=lambda: (set(), set())) == 1
    assert not journal.exists()
    assert restarted.purge_owner_entries("alice", reference_collector=lambda: pytest.fail("unnecessary scan")) == 0


def test_unsafe_path_is_recoverable_without_unlocking_username(tmp_path, monkeypatch):
    _make_db(tmp_path, monkeypatch)
    handler = _make_handler(tmp_path)
    uid = _build_upload_id("old.txt")
    outside = tmp_path / uid
    outside.write_bytes(b"private historical bytes")
    _index_row(handler, "alice:outside", uid, outside)
    client, mgr = _make_client(tmp_path, handler)
    with client:
        failed = client.request("DELETE", "/api/auth/users", json={"username": "alice"})
        assert failed.status_code == 500
        assert "account-deletion-recovery.md" in failed.json()["detail"]
        assert outside.exists()
        assert "alice" in mgr.deleting_users and "alice" not in mgr.users
        assert not mgr.create_user("alice", "NewPass12345!", is_admin=False)
        journal = next((Path(handler.upload_dir) / ".deletion-recovery").glob("*.json"))
        entry = json.loads(journal.read_text())["obligations"][0]
        assert entry["row"]["cleanup_recovery"]["status"] == "operator_action_required"

        # Operator identifies the exact historical file independently and
        # restores it into authorized storage. The service never unlinks it
        # outside its own root and verifies the recorded digest on retry.
        confined = Path(handler.get_upload_dir()) / uid
        outside.rename(confined)
        retry = client.request("DELETE", "/api/auth/users", json={"username": "alice"})
        assert retry.status_code == 200, retry.text
        assert not confined.exists() and not journal.exists()
        assert "alice" not in mgr.deleting_users
        assert mgr.create_user("alice", "NewPass12345!", is_admin=False)


def test_reference_transaction_fences_deletion_until_commit(tmp_path, monkeypatch):
    from src.upload_handler import reserve_upload_ids

    factory = _make_db(tmp_path, monkeypatch)
    handler = _make_handler(tmp_path)
    own = _add_upload(handler, "alice:h1", "alice")
    client, mgr = _make_client(tmp_path, handler)
    with client, factory() as db:
        assert reserve_upload_ids(handler, "alice", {own["id"]}, db=db) is None
        db.add(Document(id="shared", title="shared", owner=None, current_content=f"/api/upload/{own['id']}"))
        db.flush()
        # Deletion does not revoke the account or enter SQL cleanup until
        # the reference transaction releases the owner's shared fence.
        blocked = client.request("DELETE", "/api/auth/users", json={"username": "alice"})
        assert blocked.status_code == 409, blocked.text
        assert "alice" in mgr.users and "alice" not in mgr.deleting_users
        assert Path(own["path"]).exists()
        db.commit()
        retry = client.request("DELETE", "/api/auth/users", json={"username": "alice"})
        assert retry.status_code == 200, retry.text
    assert Path(own["path"]).exists()
    assert "alice" not in mgr.deleting_users


def test_reference_transaction_releases_on_rollback_and_close(tmp_path, monkeypatch):
    from src.upload_handler import reserve_upload_ids
    from src.upload_reference_guard import UploadReferenceBusy

    factory = _make_db(tmp_path, monkeypatch)
    handler = _make_handler(tmp_path)
    own = _add_upload(handler, "alice:h1", "alice")
    for ending in ("rollback", "close"):
        db = factory()
        try:
            assert reserve_upload_ids(handler, "alice", {own["id"]}, db=db) is None
            with db.begin_nested():
                db.add(Document(id="nested-" + ending, title="fixture", owner="alice", current_content="x"))
            with pytest.raises(UploadReferenceBusy):
                with handler.deletion_reference_guard("alice"):
                    pass
            getattr(db, ending)()
            with handler.deletion_reference_guard("alice"):
                pass
        finally:
            db.close()


def test_deletion_scan_blocks_target_reservations_not_unrelated_owners(tmp_path, monkeypatch):
    from src.upload_handler import reserve_upload_ids
    from routes import upload_routes

    factory = _make_db(tmp_path, monkeypatch)
    handler = _make_handler(tmp_path)
    own = _add_upload(handler, "alice:h1", "alice")
    other = _add_upload(handler, "bob:h2", "bob")
    original = upload_routes._collect_persisted_upload_references
    observed = []

    def competing_scan():
        # A separate handler models another process opening the same lock
        # file. The owner fence is not a Python-instance-only lock.
        contender = UploadHandler(handler.base_dir, handler.upload_dir)
        with factory() as db:
            observed.append(reserve_upload_ids(contender, "alice", {own["id"]}, db=db))
            observed.append(reserve_upload_ids(contender, "bob", {other["id"]}, db=db))
            db.rollback()
        return original()

    monkeypatch.setattr(upload_routes, "_collect_persisted_upload_references", competing_scan)
    client, mgr = _make_client(tmp_path, handler)
    with client:
        response = client.request("DELETE", "/api/auth/users", json={"username": "alice"})
    assert response.status_code == 200, response.text
    assert observed == [own["id"], None]
    assert not Path(own["path"]).exists() and Path(other["path"]).exists()
    assert "alice" not in mgr.deleting_users


def test_cleanup_reference_expansion_preserves_canonical_and_historical_matches():
    from src.upload_deletion import _LEGACY_REF_RE
    from src.upload_handler import extract_cleanup_upload_ids, extract_upload_ids

    # Compare against full independent canonical + historical scans, including
    # ambiguous punctuation and oversized suffixes. The optimized scanner must
    # not lose references merely because the same body contains unrelated text.
    uid = "a" * 32
    suffixes = ("", ".", ".txt", ".jpg-1", ".v1_final", ".-",
                "._", "." + "a" * 222, "." + "a" * 223,
                ".txt-" + "a" * 300, ".jpg-1.more", ".abc_123")
    values = [
        prefix + uid + suffix + ending
        for prefix in ("", "url /api/upload/", "f", "_")
        for suffix in suffixes
        for ending in ("", " ", ".", ")", "-tail", "_", ".next")
    ]
    values.append(" ".join(values))
    for value in values:
        expected = extract_upload_ids(value) | set(_LEGACY_REF_RE.findall(value))
        assert extract_cleanup_upload_ids(value) == expected, value


def test_owner_reference_fence_is_visible_to_a_separate_process(tmp_path):
    import subprocess
    import sys

    handler = _make_handler(tmp_path)
    code = """
import sys
from src.upload_reference_guard import owner_reference_lock, UploadReferenceBusy
for owner in ("alice", "bob"):
    try:
        with owner_reference_lock(sys.argv[1], owner, exclusive=False):
            print(owner, "acquired")
    except UploadReferenceBusy:
        print(owner, "busy")
"""
    with handler.deletion_reference_guard("alice"):
        result = subprocess.run([sys.executable, "-c", code, handler.upload_dir],
                                capture_output=True, text=True, timeout=15, check=True)
    assert result.stdout.splitlines() == ["alice busy", "bob acquired"]


@pytest.mark.asyncio
async def test_upload_lifecycle_rejects_recreated_account_stamp(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from fastapi import HTTPException
    from src.upload_reference_guard import run_upload_lifecycle

    _make_db(tmp_path, monkeypatch)
    handler = _make_handler(tmp_path)
    client, mgr = _make_client(tmp_path, handler)
    admitted = mgr.get_user_created_stamp("alice")
    assert admitted is not None
    with client:
        deleted = client.request("DELETE", "/api/auth/users", json={"username": "alice"})
        assert deleted.status_code == 200
        assert mgr.create_user("alice", "NewPass12345!", is_admin=False)
    assert mgr.get_user_created_stamp("alice") != admitted
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(auth_manager=mgr)),
                              state=SimpleNamespace(owner_created=admitted))
    called = []
    with pytest.raises(HTTPException) as exc:
        await run_upload_lifecycle(request, "alice", handler, lambda: called.append(True))
    assert exc.value.status_code == 403
    assert called == []


