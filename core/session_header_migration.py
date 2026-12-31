"""Recoverable, dialect-aware migration and key lifecycle for encrypted Session.headers.

Supports both SQLite and PostgreSQL:
- On PostgreSQL, upgrades legacy `JSON`/`JSONB` `sessions.headers` columns to
  `TEXT` (`ALTER TABLE sessions ALTER COLUMN headers TYPE TEXT USING headers::text`)
  before writing `enc:` ciphertext.
- On SQLite, stores `enc:` ciphertext directly in the existing `sessions.headers`
  column without table rebuilds or data loss.
- Runs in bounded transactional batches so interrupted migrations leave already-
  migrated rows validly encrypted and remaining rows valid readable plaintext,
  allowing clean idempotent resumption on restart.
- Refuses to auto-generate a new `.app_key` when `enc:` rows already exist and
  the key file is missing (preventing silent credential loss).
- Rollback procedures NEVER silently restore vulnerable plaintext persistence;
  emergency plaintext downgrade requires explicit operator opt-in and a pre-
  operation `0o600` backup snapshot.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import secrets
import sqlite3
from typing import Any

from sqlalchemy import inspect as sa_inspect, text

from core.platform_compat import safe_chmod
from src import secret_storage
from src.secret_storage import (
    SecretDecryptionError,
    SecretStorageError,
    decrypt_json_strict,
    encrypt_json,
    is_encrypted,
    is_fernet_shaped,
    reencrypt_value,
)

logger = logging.getLogger(__name__)


def _sqlite_path_from_engine(target_engine) -> Path | None:
    url = getattr(target_engine, "url", None)
    if url is None or url.get_backend_name() != "sqlite":
        return None
    db = getattr(url, "database", None) or ""
    if not db or db == ":memory:":
        return None
    return Path(db)


def _ensure_postgresql_text_column(target_engine) -> bool:
    """Convert PostgreSQL sessions.headers from JSON/JSONB to TEXT if needed."""
    with target_engine.begin() as conn:
        if conn.dialect.name != "postgresql":
            return False
        inspector = sa_inspect(conn)
        if not inspector.has_table("sessions"):
            return False
        cols = {c["name"]: c for c in inspector.get_columns("sessions")}
        hdr_col = cols.get("headers")
        if hdr_col is None:
            return False
        col_type_str = str(hdr_col.get("type", "")).upper()
        if "JSON" in col_type_str:
            conn.execute(
                text(
                    "ALTER TABLE sessions ALTER COLUMN headers TYPE TEXT "
                    "USING CASE WHEN headers IS NULL THEN '{}' ELSE headers::text END"
                )
            )
            logger.info("Migrated PostgreSQL sessions.headers column type from %s to TEXT", col_type_str)
            return True
    return False


# Some legacy rows hold the headers object double-encoded (a JSON string whose
# content is the object JSON), see the unwrap in routes/email/email_routes.py.
# Decode at most this many times before treating the row as unusable.
_LEGACY_HEADERS_MAX_JSON_DECODES = 3
SESSION_HEADERS_QUARANTINE_KEY = "__odysseus_session_headers_quarantine_v1__"


def legacy_header_ciphertext(raw: Any) -> str | None:
    """Recognize a whole scalar token, including supported legacy JSON wrapping.

    Decode at most three supported wrapping layers for normalization. A
    deeper scalar is checked to distinguish excessive wrapping of possible
    ciphertext from an unreadable plaintext object; unknown nesting fails
    closed instead of hiding existing encrypted records from key preflight.
    """
    max_probe_depth = 8
    for depth in range(max_probe_depth + 1):
        if not isinstance(raw, str):
            return None
        if is_encrypted(raw):
            if depth <= _LEGACY_HEADERS_MAX_JSON_DECODES:
                return raw
            if is_fernet_shaped(raw):
                raise SecretStorageError(
                    "Encrypted session header exceeds supported wrapping depth; preserve and repair offline."
                )
            return None
        if not raw.lstrip().startswith('"'):
            return None
        if depth == max_probe_depth:
            raise SecretStorageError("Unknown deeply wrapped session header; preserve and inspect offline.")
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            return None
    return None


def iter_session_header_ciphertexts(conn):
    """Stream candidate scalar header tokens without decoding ordinary objects."""
    rows = conn.execute(
        text(
            "SELECT id, CAST(headers AS TEXT) FROM sessions "
            "WHERE CAST(headers AS TEXT) LIKE :plain "
            "OR ltrim(CAST(headers AS TEXT), :whitespace) LIKE :quoted"
        ).execution_options(yield_per=1000),
        {"plain": "enc:%", "whitespace": " \t\r\n", "quoted": '"%'},
    )
    for sid, raw in rows:
        token = legacy_header_ciphertext(raw)
        if token is not None:
            yield sid, token


def _quarantined_legacy_headers(
    raw: Any, *, reason: str = "legacy value is not a JSON object"
) -> dict[str, Any]:
    """Wrap an unreadable value for encrypted recovery."""
    return {SESSION_HEADERS_QUARANTINE_KEY: {"reason": reason, "original": raw}}


def _is_quarantine_envelope(parsed: Any) -> bool:
    return (
        isinstance(parsed, dict)
        and set(parsed) == {SESSION_HEADERS_QUARANTINE_KEY}
        and isinstance(parsed.get(SESSION_HEADERS_QUARANTINE_KEY), dict)
        and "original" in parsed[SESSION_HEADERS_QUARANTINE_KEY]
    )


def runtime_session_headers(parsed: Any) -> Any:
    """Hide pre-upgrade in-column quarantine envelopes from runtime consumers."""
    return {} if _is_quarantine_envelope(parsed) else parsed


def recover_quarantined_session_headers(raw: str) -> Any:
    """Decrypt and return the original value from a quarantine envelope."""
    parsed = decrypt_json_strict(raw, context="quarantined sessions.headers")
    envelope = parsed.get(SESSION_HEADERS_QUARANTINE_KEY) if isinstance(parsed, dict) else None
    if (
        not isinstance(parsed, dict)
        or set(parsed) != {SESSION_HEADERS_QUARANTINE_KEY}
        or not isinstance(envelope, dict)
        or "original" not in envelope
    ):
        raise ValueError("session headers value is not a recognized quarantine envelope")
    return envelope["original"]


def _parse_legacy_plaintext_headers(raw: Any, session_id: str) -> dict[str, Any]:
    if raw is None or raw == "":
        return {}
    if isinstance(raw, dict):
        return dict(raw)
    if not isinstance(raw, str):
        raise SecretDecryptionError(
            f"Session {session_id} headers has unexpected column type ({type(raw).__name__})"
        )
    parsed: Any = raw
    for _ in range(_LEGACY_HEADERS_MAX_JSON_DECODES):
        if not isinstance(parsed, str):
            break
        try:
            parsed = json.loads(parsed)
        except Exception as exc:
            raise SecretDecryptionError(
                f"Session {session_id} contains malformed plaintext headers JSON ({type(exc).__name__})"
            ) from exc
    if parsed is None:
        return {}
    if not isinstance(parsed, dict):
        raise SecretDecryptionError(
            f"Session {session_id} headers JSON must be an object, got {type(parsed).__name__}"
        )
    return parsed


def _ensure_header_quarantine_column(target_engine) -> None:
    with target_engine.begin() as conn:
        if "headers_quarantine" in {c["name"] for c in sa_inspect(conn).get_columns("sessions")}:
            return
        if conn.dialect.name == "sqlite":
            # SQLite has no ADD COLUMN IF NOT EXISTS. Serialize the recheck
            # and schema change across simultaneous legacy startups.
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            if "headers_quarantine" not in {c["name"] for c in sa_inspect(conn).get_columns("sessions")}:
                conn.execute(text("ALTER TABLE sessions ADD COLUMN headers_quarantine TEXT"))
        else:
            conn.execute(text("ALTER TABLE sessions ADD COLUMN IF NOT EXISTS headers_quarantine TEXT"))


def _classify_header(raw, sid):
    """Classify without writing or creating a key."""
    if raw is None or raw == "" or raw == "{}":
        return "empty", None
    token = legacy_header_ciphertext(raw)
    if token is not None and is_fernet_shaped(token):
        if not secret_storage.key_exists():
            raise SecretStorageError(
                f"Encrypted session headers exist (session {sid}), but the app key is missing. "
                "Restore the original key file before restarting."
            )
        try:
            plaintext = secret_storage.decrypt_strict(token, context=f"sessions.headers[{sid}]")
        except SecretDecryptionError as exc:
            return "unreadable", exc
        try:
            parsed = json.loads(plaintext)
        except (ValueError, RecursionError):
            return "invalid_payload", None
        if parsed is None:
            parsed = {}
        if not isinstance(parsed, dict):
            return "invalid_payload", None
        if _is_quarantine_envelope(parsed):
            return "legacy_quarantine", token
        return "encrypted", token
    try:
        return "plaintext", _parse_legacy_plaintext_headers(raw, sid)
    except SecretDecryptionError:
        return "invalid_plaintext", None


def _check_quarantine(raw, sid):
    if raw is None:
        return False
    context = f"sessions.headers_quarantine[{sid}]"
    if not is_fernet_shaped(raw):
        raise SecretStorageError(f"Unrecognized {context}; restore from backup.")
    if not secret_storage.key_exists():
        raise SecretStorageError(f"Encryption key missing for {context}; restore the original key.")
    try:
        recover_quarantined_session_headers(raw)
    except (SecretStorageError, ValueError):
        raise SecretDecryptionError(
            f"Cannot read {context}; restore the original key or backup."
        ) from None
    return True


def _needs_quarantine(kind):
    return kind in ("legacy_quarantine", "invalid_plaintext", "invalid_payload", "unreadable")


def migrate_encrypt_session_headers(
    target_engine,
    *,
    batch_size: int = 100,
    verified_key_digest: bytes | None = None,
) -> dict[str, int]:
    """Normalize legacy headers and retain damaged values in same-row quarantine.

    Before any schema or row writes, inspect all existing header ciphertext.
    If no ciphertext authenticates with the active key, refuse unless the
    startup-wide preflight authenticated other stored values with that exact
    key. Mixed failures are not proof of corruption: retain the original
    bytes for recovery rather than trusting or discarding them.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be >= 1")

    stats = {
        "scanned": 0,
        "migrated": 0,
        "already_encrypted": 0,
        "empty": 0,
        "quarantined": 0,
        "batches_committed": 0,
    }
    needs_write = False
    verified = 0
    first_failure = None
    if verified_key_digest is not None and secret_storage.existing_key_digest() != verified_key_digest:
        raise SecretStorageError("App key changed after startup preflight; restart with the original key.")

    with target_engine.connect() as conn:
        inspector = sa_inspect(conn)
        if not inspector.has_table("sessions"):
            return stats
        cols = {c["name"]: c for c in inspector.get_columns("sessions")}
        if "headers" not in cols:
            return stats
        quarantine_column = "headers_quarantine" if "headers_quarantine" in cols else "NULL"
        rows = conn.execute(text(
            f"SELECT id, CAST(headers AS TEXT), {quarantine_column} FROM sessions"
        ).execution_options(yield_per=batch_size))
        for sid, raw, quarantine in rows:
            stats["scanned"] += 1
            if _check_quarantine(quarantine, sid):
                verified += 1
            kind, value = _classify_header(raw, sid)
            if kind in ("encrypted", "legacy_quarantine", "invalid_payload"):
                verified += 1
            if kind == "unreadable" and first_failure is None:
                first_failure = value
            if _needs_quarantine(kind) and quarantine is not None:
                raise SecretStorageError(
                    f"Session {sid} has damaged headers and an existing quarantine; "
                    "recover the earlier quarantine before repairing this row."
                )
            if kind == "empty":
                stats["empty"] += 1
            elif kind == "encrypted" and value == raw:
                stats["already_encrypted"] += 1
            else:
                needs_write = True

    if first_failure is not None and not verified and verified_key_digest is None:
        raise first_failure
    if verified:
        observed_digest = secret_storage.existing_key_digest()
        if verified_key_digest is not None and observed_digest != verified_key_digest:
            raise SecretStorageError("App key changed during header preflight; restart with the original key.")
        verified_key_digest = observed_digest

    _ensure_postgresql_text_column(target_engine)
    _ensure_header_quarantine_column(target_engine)

    # Common restart: all rows were already canonical, no second scan or
    # decryption is necessary because no data mutation is attempted.
    if not needs_write:
        return stats

    stats["scanned"] = stats["already_encrypted"] = stats["empty"] = 0
    last_id: str | None = None
    while True:
        with target_engine.begin() as conn:
            if verified_key_digest is not None and secret_storage.existing_key_digest() != verified_key_digest:
                raise SecretStorageError("App key changed during header migration; restart with the original key.")
            if conn.dialect.name == "sqlite":
                conn.exec_driver_sql("BEGIN IMMEDIATE")
            lock = " FOR UPDATE" if conn.dialect.name == "postgresql" else ""
            where = "" if last_id is None else " WHERE id > :last_id"
            params = {"lim": batch_size}
            if last_id is not None:
                params["last_id"] = last_id
            rows = conn.execute(text(
                "SELECT id, CAST(headers AS TEXT), headers_quarantine FROM sessions"
                + where + " ORDER BY id LIMIT :lim" + lock
            ), params).fetchall()
            if not rows:
                break

            batch_migrated = 0
            for sid, raw, quarantine in rows:
                stats["scanned"] += 1
                last_id = sid
                # A batch is a new transaction. Reinspect the current row,
                # rather than trusting a previous snapshot before writing.
                _check_quarantine(quarantine, sid)
                kind, value = _classify_header(raw, sid)
                if kind == "empty":
                    stats["empty"] += 1
                    continue
                if kind == "encrypted":
                    if value == raw:
                        stats["already_encrypted"] += 1
                        continue
                    encrypted = value
                elif _needs_quarantine(kind):
                    if kind == "unreadable" and verified_key_digest is None:
                        raise value
                    if quarantine is not None:
                        raise SecretStorageError(
                            f"Session {sid} has an existing header quarantine; recover it before repair."
                        )
                    if kind == "legacy_quarantine":
                        preserved = value
                    else:
                        reason = (
                            "legacy value is not a JSON object" if kind == "invalid_plaintext"
                            else "encrypted headers unreadable with active key"
                        )
                        envelope = _quarantined_legacy_headers(raw, reason=reason)
                        preserved = encrypt_json(envelope)
                        if decrypt_json_strict(preserved, context="session header quarantine") != envelope:
                            raise SecretStorageError(f"Quarantine verification failed for session {sid}")
                    conn.execute(
                        text("UPDATE sessions SET headers = '{}', headers_quarantine = :q WHERE id = :id"),
                        {"q": preserved, "id": sid},
                    )
                    logger.warning("Retained unreadable headers in quarantine for session %s", sid)
                    stats["quarantined"] += 1
                    batch_migrated += 1
                    continue
                else:
                    if not value:
                        conn.execute(text("UPDATE sessions SET headers = '{}' WHERE id = :id"), {"id": sid})
                        stats["empty"] += 1
                        batch_migrated += 1
                        continue
                    encrypted = encrypt_json(value)
                    if decrypt_json_strict(encrypted, context=f"sessions.headers[{sid}]") != value:
                        raise SecretStorageError(f"Encryption verification failed for session {sid}")

                conn.execute(
                    text("UPDATE sessions SET headers = :h WHERE id = :id"),
                    {"h": encrypted, "id": sid},
                )
                batch_migrated += 1
                stats["migrated"] += 1

            if batch_migrated:
                stats["batches_committed"] += 1

    if stats["migrated"] or stats["quarantined"]:
        logger.info(
            "Migrated session headers on %d row(s), retained %d quarantine(s) across %d batch(es)",
            stats["migrated"], stats["quarantined"], stats["batches_committed"],
        )
    return stats


def read_session_header_quarantine(target_engine, session_id: str) -> Any:
    """Offline operator recovery: return the original, never activate it as headers.

    Caller must control the database and app key. This is deliberately not an
    HTTP or agent-tool interface. Do not print the returned secret material.
    """
    with target_engine.connect() as conn:
        raw = conn.execute(
            text("SELECT headers_quarantine FROM sessions WHERE id = :id"),
            {"id": session_id},
        ).scalar_one()
        if not _check_quarantine(raw, session_id):
            raise ValueError("session has no retained header quarantine")
        return recover_quarantined_session_headers(raw)


def verify_session_headers_readable(target_engine) -> dict[str, Any]:
    """Non-destructively verify active headers and retained quarantines.

    Never logs header values or secrets.
    """
    report: dict[str, Any] = {
        "total": 0,
        "encrypted": 0,
        "empty": 0,
        "plaintext": 0,
        "unreadable_ids": [],
    }
    with target_engine.connect() as conn:
        inspector = sa_inspect(conn)
        if not inspector.has_table("sessions"):
            return report
        cols = {c["name"] for c in inspector.get_columns("sessions")}
        quarantine_column = "headers_quarantine" if "headers_quarantine" in cols else "NULL"
        rows = conn.execute(text(
            f"SELECT id, headers, {quarantine_column} FROM sessions ORDER BY id"
        ))
        for sid, raw, quarantine in rows:
            report["total"] += 1
            try:
                _check_quarantine(quarantine, sid)
            except SecretStorageError:
                report["unreadable_ids"].append(sid)
            if raw is None or raw == "" or raw == "{}":
                report["empty"] += 1
                continue
            if isinstance(raw, str) and is_encrypted(raw):
                try:
                    decrypt_json_strict(raw, context=f"sessions.headers[{sid}]")
                    report["encrypted"] += 1
                except SecretDecryptionError:
                    if sid not in report["unreadable_ids"]:
                        report["unreadable_ids"].append(sid)
            else:
                try:
                    parsed = _parse_legacy_plaintext_headers(raw, sid)
                    if not parsed:
                        report["empty"] += 1
                    else:
                        report["plaintext"] += 1
                except SecretDecryptionError:
                    if sid not in report["unreadable_ids"]:
                        report["unreadable_ids"].append(sid)
    return report


def rotate_session_headers_key(
    target_engine,
    *,
    old_key: bytes,
    new_key: bytes,
) -> dict[str, int]:
    """Re-encrypt all encrypted `sessions.headers` rows from `old_key` to `new_key` atomically.

    All rows are rotated inside a single transaction so a partial failure rolls
    back cleanly without leaving mixed-key ciphertext.

    This rotates active headers and same-row quarantine only. It is not a full `.app_key` rotation:
    email passwords, signatures, endpoint keys and every other `enc:` value
    stay under `old_key`, so swapping the key file after calling this alone
    makes those values unreadable.
    """
    rotated = 0
    skipped = 0
    with target_engine.begin() as conn:
        if conn.dialect.name == "sqlite":
            conn.exec_driver_sql("BEGIN IMMEDIATE")
        cols = {c["name"] for c in sa_inspect(conn).get_columns("sessions")}
        quarantine_column = "headers_quarantine" if "headers_quarantine" in cols else "NULL"
        lock = " FOR UPDATE" if conn.dialect.name == "postgresql" else ""
        rows = conn.execute(text(
            f"SELECT id, headers, {quarantine_column} FROM sessions ORDER BY id" + lock
        )).fetchall()
        for sid, raw, quarantine in rows:
            updates = {}
            if isinstance(raw, str) and is_encrypted(raw):
                updates["headers"] = reencrypt_value(
                    raw, old_key=old_key, new_key=new_key, context=f"sessions.headers[{sid}]"
                )
            if quarantine is not None:
                if not is_fernet_shaped(quarantine):
                    raise SecretStorageError(f"Invalid sessions.headers_quarantine[{sid}]; restore backup.")
                updates["headers_quarantine"] = reencrypt_value(
                    quarantine, old_key=old_key, new_key=new_key,
                    context=f"sessions.headers_quarantine[{sid}]",
                )
            if not updates:
                skipped += 1
                continue
            assignments = ", ".join(f"{column} = :{column}" for column in updates)
            conn.execute(text(f"UPDATE sessions SET {assignments} WHERE id = :id"),
                         {**updates, "id": sid})
            rotated += 1
    logger.info("Rotated encryption key on %d session header row(s) (skipped=%d)", rotated, skipped)
    return {"rotated": rotated, "skipped": skipped}


def backup_sqlite_database(source_db_path: str | Path, backup_path: str | Path) -> Path:
    """Create a crash-safe, mode-0600 online backup of a SQLite database."""
    src = Path(source_db_path)
    dst = Path(backup_path)
    if not src.is_file():
        raise FileNotFoundError(f"Source SQLite database not found: {src}")
    if dst.is_symlink():
        raise SecretStorageError(f"Backup path must not be a symlink: {dst}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_dst = dst.parent / f".{dst.name}.{secrets.token_hex(8)}.tmp"
    src_conn = None
    dst_conn = None
    try:
        # Pre-create temp file with 0o600 before sqlite opens it.
        fd = os.open(str(tmp_dst), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
        src_conn = sqlite3.connect(str(src))
        dst_conn = sqlite3.connect(str(tmp_dst))
        src_conn.backup(dst_conn)
        dst_conn.commit()
    except BaseException:
        if dst_conn is not None:
            dst_conn.close()
            dst_conn = None
        if src_conn is not None:
            src_conn.close()
            src_conn = None
        try:
            if tmp_dst.exists():
                tmp_dst.unlink()
        except OSError:
            pass
        raise
    finally:
        if dst_conn is not None:
            dst_conn.close()
        if src_conn is not None:
            src_conn.close()
    safe_chmod(tmp_dst, 0o600)
    os.replace(tmp_dst, dst)
    safe_chmod(dst, 0o600)
    return dst


def emergency_rollback_session_headers_to_plaintext(
    target_engine,
    *,
    confirm_plaintext_downgrade: bool = False,
    backup_path: str | Path | None = None,
) -> dict[str, int]:
    """Explicit break-glass downgrade helper (NEVER runs silently or automatically).

    Requires:
    - `confirm_plaintext_downgrade=True` (explicit operator acknowledgement that
      this re-exposes plaintext credentials for an emergency code downgrade).
    - For SQLite engines, an explicit `backup_path` where an encrypted `0o600`
      online snapshot is written BEFORE modifying any row.
    - All encrypted rows must decrypt cleanly; any decryption error aborts and
      rolls back the entire transaction without partial plaintext writes.
    """
    if not confirm_plaintext_downgrade:
        raise SecretStorageError(
            "Refusing silent plaintext rollback of sessions.headers. "
            "Standard rollback uses the pre-migration backup snapshot; pass "
            "confirm_plaintext_downgrade=True with an explicit backup_path only "
            "for an operator-approved emergency downgrade."
        )

    sqlite_src = _sqlite_path_from_engine(target_engine)
    if sqlite_src is not None:
        if not backup_path:
            raise SecretStorageError(
                "Emergency plaintext rollback on SQLite requires an explicit backup_path "
                "so an encrypted 0600 snapshot is preserved beforehand."
            )
        backup_sqlite_database(sqlite_src, backup_path)

    restored = 0
    skipped = 0
    with target_engine.begin() as conn:
        rows = conn.execute(text("SELECT id, headers FROM sessions ORDER BY id")).fetchall()
        for sid, raw in rows:
            if not (isinstance(raw, str) and is_encrypted(raw)):
                skipped += 1
                continue
            decoded = decrypt_json_strict(raw, context=f"sessions.headers[{sid}]")
            if _is_quarantine_envelope(decoded):
                raise SecretStorageError("Migrate legacy header quarantine before emergency downgrade.")
            serialized = json.dumps(decoded, separators=(",", ":"), sort_keys=True)
            conn.execute(
                text("UPDATE sessions SET headers = :h WHERE id = :id"),
                {"h": serialized, "id": sid},
            )
            restored += 1

    logger.warning(
        "Emergency operator-confirmed rollback decrypted %d session header row(s) to plaintext (skipped=%d)",
        restored,
        skipped,
    )
    return {"restored_plaintext": restored, "skipped": skipped}
