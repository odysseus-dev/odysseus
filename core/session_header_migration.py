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


def _quarantined_legacy_headers(raw: Any) -> dict[str, Any]:
    """Wrap an unreadable legacy value for encrypted in-column recovery."""
    return {
        SESSION_HEADERS_QUARANTINE_KEY: {
            "reason": "legacy value is not a JSON object",
            "original": raw,
        }
    }


def runtime_session_headers(parsed: Any) -> Any:
    """Hide a recognized quarantine envelope from outbound header consumers."""
    if (
        isinstance(parsed, dict)
        and set(parsed) == {SESSION_HEADERS_QUARANTINE_KEY}
        and isinstance(parsed.get(SESSION_HEADERS_QUARANTINE_KEY), dict)
        and "original" in parsed[SESSION_HEADERS_QUARANTINE_KEY]
    ):
        return {}
    return parsed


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


def migrate_encrypt_session_headers(
    target_engine,
    *,
    batch_size: int = 100,
) -> dict[str, int]:
    """Encrypt all non-empty plaintext `sessions.headers` rows in bounded batches.

    Idempotent and resumable:
    - Rows already prefixed with `enc:` are skipped (never double-encrypted).
    - Empty (`NULL`, `""`, `"{}"`) rows remain `"{}"` without requiring secrets.
    - If ANY `enc:` row exists while `data/.app_key` is missing, fails immediately
      with `SecretStorageError` instead of generating a mismatched key.
    - Verifies decrypt round-trip of every newly encrypted value before committing
      each batch.
    - Legacy plaintext that cannot be read as a JSON object (malformed, a list,
      a scalar, nested deeper than `_LEGACY_HEADERS_MAX_JSON_DECODES`) is retained
      in an encrypted in-column quarantine envelope and logged by session id, so
      one bad row cannot block startup or lose recoverable source data. Key loss
      and undecryptable `enc:` rows still abort.
    - Never logs header names, Bearer tokens, or row payloads.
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

    with target_engine.connect() as conn:
        inspector = sa_inspect(conn)
        if not inspector.has_table("sessions"):
            return stats
        cols = {c["name"] for c in inspector.get_columns("sessions")}
        if "headers" not in cols:
            return stats

    _ensure_postgresql_text_column(target_engine)

    # Pre-flight: detect key loss BEFORE any write or key generation occurs.
    with target_engine.connect() as conn:
        encrypted_probe = conn.execute(
            text("SELECT id FROM sessions WHERE headers LIKE 'enc:%' LIMIT 1")
        ).first()
        if encrypted_probe is not None and not secret_storage.key_exists():
            raise SecretStorageError(
                f"Encrypted session headers exist (e.g. session {encrypted_probe[0]}), "
                f"but encryption key is missing at {secret_storage._KEY_PATH}. "
                "Refusing to generate a new mismatched key; restore the original key file."
            )

    last_id: str | None = None
    while True:
        with target_engine.begin() as conn:
            if last_id is None:
                rows = conn.execute(
                    text("SELECT id, CAST(headers AS TEXT) AS headers FROM sessions ORDER BY id LIMIT :lim"),
                    {"lim": batch_size},
                ).fetchall()
            else:
                rows = conn.execute(
                    text(
                        "SELECT id, CAST(headers AS TEXT) AS headers FROM sessions WHERE id > :last_id "
                        "ORDER BY id LIMIT :lim"
                    ),
                    {"last_id": last_id, "lim": batch_size},
                ).fetchall()

            if not rows:
                break

            batch_migrated = 0
            for sid, raw_headers in rows:
                stats["scanned"] += 1
                last_id = sid

                if raw_headers is None or raw_headers == "" or raw_headers == "{}":
                    stats["empty"] += 1
                    continue

                if isinstance(raw_headers, str) and is_encrypted(raw_headers):
                    # Verify key can decrypt existing ciphertext rather than leaving silent breakage.
                    decrypt_json_strict(raw_headers, context=f"sessions.headers[{sid}]")
                    stats["already_encrypted"] += 1
                    continue

                try:
                    parsed = _parse_legacy_plaintext_headers(raw_headers, sid)
                except SecretDecryptionError as exc:
                    logger.warning(
                        "Quarantined unreadable legacy plaintext headers on session %s (%s)",
                        sid,
                        exc.__cause__.__class__.__name__ if exc.__cause__ else "not a JSON object",
                    )
                    quarantined = _quarantined_legacy_headers(raw_headers)
                    encrypted = encrypt_json(quarantined)
                    verified = decrypt_json_strict(
                        encrypted,
                        context=f"sessions.headers quarantine[{sid}]",
                    )
                    if verified != quarantined:
                        raise SecretStorageError(
                            f"Quarantine encryption round-trip verification failed for session {sid}"
                        )
                    conn.execute(
                        text("UPDATE sessions SET headers = :h WHERE id = :id"),
                        {"h": encrypted, "id": sid},
                    )
                    stats["quarantined"] += 1
                    batch_migrated += 1
                    continue
                if not parsed:
                    if raw_headers != "{}":
                        conn.execute(
                            text("UPDATE sessions SET headers = :h WHERE id = :id"),
                            {"h": "{}", "id": sid},
                        )
                    stats["empty"] += 1
                    continue

                encrypted = encrypt_json(parsed)
                # Verify round-trip before commit so no corrupt write is ever persisted.
                verified = decrypt_json_strict(encrypted, context=f"sessions.headers[{sid}]")
                if verified != parsed:
                    raise SecretStorageError(
                        f"Encryption round-trip verification failed for session {sid}"
                    )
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
            "Encrypted plaintext session headers on %d row(s) across %d batch(es) (already_encrypted=%d, empty=%d, quarantined=%d)",
            stats["migrated"],
            stats["batches_committed"],
            stats["already_encrypted"],
            stats["empty"],
            stats["quarantined"],
        )
    return stats


def verify_session_headers_readable(target_engine) -> dict[str, Any]:
    """Non-destructively verify every session row's headers can be read/decrypted.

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
        rows = conn.execute(text("SELECT id, headers FROM sessions ORDER BY id")).fetchall()
        for sid, raw in rows:
            report["total"] += 1
            if raw is None or raw == "" or raw == "{}":
                report["empty"] += 1
                continue
            if isinstance(raw, str) and is_encrypted(raw):
                try:
                    decrypt_json_strict(raw, context=f"sessions.headers[{sid}]")
                    report["encrypted"] += 1
                except SecretDecryptionError:
                    report["unreadable_ids"].append(sid)
            else:
                try:
                    parsed = _parse_legacy_plaintext_headers(raw, sid)
                    if not parsed:
                        report["empty"] += 1
                    else:
                        report["plaintext"] += 1
                except SecretDecryptionError:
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

    This rotates `sessions.headers` only. It is not a full `.app_key` rotation:
    email passwords, signatures, endpoint keys and every other `enc:` value
    stay under `old_key`, so swapping the key file after calling this alone
    makes those values unreadable.
    """
    rotated = 0
    skipped = 0
    with target_engine.begin() as conn:
        rows = conn.execute(text("SELECT id, headers FROM sessions ORDER BY id")).fetchall()
        for sid, raw in rows:
            if not (isinstance(raw, str) and is_encrypted(raw)):
                skipped += 1
                continue
            new_ct = reencrypt_value(
                raw,
                old_key=old_key,
                new_key=new_key,
                context=f"sessions.headers[{sid}]",
            )
            conn.execute(
                text("UPDATE sessions SET headers = :h WHERE id = :id"),
                {"h": new_ct, "id": sid},
            )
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
