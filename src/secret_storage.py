"""
secret_storage.py

Fernet-based symmetric encryption for secrets stored in the SQLite/PostgreSQL DB
(IMAP / SMTP passwords, endpoint API keys, signatures, and session headers).
The key lives at `data/.app_key`, mode 0o600, generated atomically on first call.
`data/` is gitignored so the key never ships with the repo.

Threat model: protects against database-file exfiltration (stolen backup, leaked
container layer, sibling-tenant read). Does **not** protect against a live
process compromise: anyone who can read this module's memory or the key file has
plaintext.

Encrypted values carry an `enc:` prefix so migrations are idempotent: passing
ciphertext the active key decrypts to `encrypt()` is a no-op, while other text
that only starts with the prefix is encrypted like any input. Strict decryption helpers
(`decrypt_strict`, `decrypt_json_strict`) fail explicitly with
`SecretDecryptionError` on missing keys, wrong/rotated keys, or corrupted
ciphertext rather than silently discarding credentials.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import errno
import hashlib
import json
import logging
import os
from pathlib import Path
import secrets
import stat
import threading
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

from core.platform_compat import safe_chmod
from src.constants import APP_KEY_FILE

logger = logging.getLogger(__name__)

_KEY_PATH = Path(APP_KEY_FILE)
_PREFIX = "enc:"
_KEY_LOCK = threading.RLock()
_fernet: Fernet | None = None
_key_bytes: bytes | None = None


class SecretStorageError(RuntimeError):
    """Base error for secret-storage key lifecycle and integrity failures."""


class SecretDecryptionError(SecretStorageError):
    """Raised when encrypted persisted data cannot be decrypted with the active key."""


def reset_cached_key() -> None:
    """Clear in-process cached key material (used after key rotation or in tests)."""
    global _fernet, _key_bytes
    with _KEY_LOCK:
        _fernet = None
        _key_bytes = None


def key_exists() -> bool:
    """Return True if the app encryption key file exists on disk."""
    return _KEY_PATH.exists()


def _validate_key_bytes(raw: bytes) -> bytes:
    cleaned = raw.strip()
    try:
        Fernet(cleaned)
    except Exception as exc:
        raise SecretStorageError(
            f"App encryption key at {_KEY_PATH} is malformed or unreadable ({type(exc).__name__}). "
            "Restore a valid Fernet key before starting Odysseus."
        ) from exc
    return cleaned


def _fsync_parent_dir(path: Path) -> None:
    """Best-effort directory fsync so newly published key links survive power loss."""
    if os.name == "nt":
        return
    try:
        dir_fd = os.open(str(path.parent), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        try:
            os.close(dir_fd)
        except OSError:
            pass


@contextlib.contextmanager
def _key_init_file_lock(key_path: Path):
    """Exclusive cross-process lock used only as fallback when os.link is unavailable."""
    lock_path = key_path.parent / f".{key_path.name}.init.lock"
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(lock_path), flags, 0o600)
    fd_owned = True
    try:
        if os.name != "nt" and hasattr(os, "fchmod"):
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
        handle = os.fdopen(fd, "r+b")
        fd_owned = False
        with handle:
            if os.name == "nt":
                import msvcrt
                if os.fstat(handle.fileno()).st_size == 0:
                    handle.write(b"0")
                    handle.flush()
                handle.seek(0)
                from core.atomic_io import lock_windows_first_byte
                lock_windows_first_byte(handle.fileno())
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                if os.name == "nt":
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle, fcntl.LOCK_UN)
    finally:
        if fd_owned:
            try:
                os.close(fd)
            except OSError:
                pass


def _read_existing_key() -> bytes:
    try:
        before = _KEY_PATH.lstat()
    except FileNotFoundError:
        raise SecretStorageError(
            f"App encryption key is missing at {_KEY_PATH}. "
            "Restore the original key file to read existing encrypted records."
        ) from None
    except OSError as exc:
        raise SecretStorageError(f"Cannot inspect app encryption key at {_KEY_PATH} ({type(exc).__name__})") from None
    if stat.S_ISLNK(before.st_mode):
        raise SecretStorageError(f"App encryption key path must not be a symlink: {_KEY_PATH}")
    if not stat.S_ISREG(before.st_mode):
        raise SecretStorageError(f"App encryption key path must be a regular file: {_KEY_PATH}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    try:
        fd = os.open(str(_KEY_PATH), flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise SecretStorageError(f"App encryption key path must not be a symlink: {_KEY_PATH}") from exc
        if exc.errno == errno.ENOENT:
            raise SecretStorageError(
                f"App encryption key is missing at {_KEY_PATH}. "
                "Restore the original key file to read existing encrypted records."
            ) from exc
        raise SecretStorageError(
            f"Cannot read app encryption key at {_KEY_PATH} ({type(exc).__name__})"
        ) from exc
    fd_owned = True
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or not os.path.samestat(before, st):
            raise SecretStorageError(f"App encryption key path changed or is not a regular file: {_KEY_PATH}")
        if os.name != "nt" and hasattr(os, "fchmod"):
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
        fh = os.fdopen(fd, "rb")
        fd_owned = False
        with fh:
            raw = fh.read()
            after = os.fstat(fh.fileno())
            if (
                not os.path.samestat(after, _KEY_PATH.lstat())
                or st.st_size != after.st_size
                or st.st_mtime_ns != after.st_mtime_ns
            ):
                raise SecretStorageError("App encryption key changed during inspection; restart before writing.")
    except SecretStorageError:
        raise
    except OSError as exc:
        raise SecretStorageError(
            f"Cannot read app encryption key at {_KEY_PATH} ({type(exc).__name__})"
        ) from exc
    finally:
        if fd_owned:
            try:
                os.close(fd)
            except OSError:
                pass
    return _validate_key_bytes(raw)


def _create_key_exclusively() -> bytes:
    """Create and publish data/.app_key atomically with complete key bytes.

    Writes and fsyncs the generated key to a mode-0o600 sibling temporary file
    first, then publishes it without overwriting any existing key via
    ``os.link(tmp, _KEY_PATH)``. Because the destination path only becomes
    visible once the inode already holds the complete key, concurrent
    first-boot processes can never observe a 0-byte or partially written key
    file. Falls back to a cross-process lockfile + ``os.replace`` only if the
    underlying filesystem does not support hard links.
    """
    _KEY_PATH.parent.mkdir(parents=True, exist_ok=True)
    if _KEY_PATH.is_symlink():
        raise SecretStorageError(f"App encryption key path must not be a symlink: {_KEY_PATH}")

    key = Fernet.generate_key()
    tmp_path = _KEY_PATH.parent / f".{_KEY_PATH.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY

    fd = os.open(str(tmp_path), flags, 0o600)
    fd_owned = True
    try:
        try:
            if os.name != "nt" and hasattr(os, "fchmod"):
                try:
                    os.fchmod(fd, 0o600)
                except OSError:
                    pass
            fh = os.fdopen(fd, "wb")
            fd_owned = False
            with fh:
                fh.write(key)
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass
        finally:
            if fd_owned:
                try:
                    os.close(fd)
                except OSError:
                    pass

        published = False
        try:
            os.link(str(tmp_path), str(_KEY_PATH))
            published = True
        except FileExistsError:
            return _read_existing_key()
        except (OSError, NotImplementedError) as exc:
            link_unsupported = isinstance(exc, NotImplementedError) or exc.errno in {
                errno.EPERM,
                errno.EACCES,
                errno.EOPNOTSUPP,
                errno.ENOTSUP,
                errno.EXDEV,
                errno.EMLINK,
            }
            if not link_unsupported:
                raise
            with _key_init_file_lock(_KEY_PATH):
                if _KEY_PATH.is_symlink():
                    raise SecretStorageError(
                        f"App encryption key path must not be a symlink: {_KEY_PATH}"
                    )
                if _KEY_PATH.exists():
                    return _read_existing_key()
                os.replace(str(tmp_path), str(_KEY_PATH))
                published = True

        if published:
            _fsync_parent_dir(_KEY_PATH)
            safe_chmod(_KEY_PATH, 0o600)
            logger.info("Generated new app key at %s", _KEY_PATH)
            return key
    finally:
        try:
            tmp_path.unlink()
        except OSError:
            pass
    return _read_existing_key()


def _load_or_create_key() -> bytes:
    with _KEY_LOCK:
        if _KEY_PATH.is_symlink():
            raise SecretStorageError(f"App encryption key path must not be a symlink: {_KEY_PATH}")
        if _KEY_PATH.exists():
            return _read_existing_key()
        return _create_key_exclusively()


def get_app_key_bytes() -> bytes:
    """Return the instance secret key bytes from data/.app_key."""
    global _fernet, _key_bytes
    with _KEY_LOCK:
        if _fernet is None or _key_bytes is None:
            _key_bytes = _load_or_create_key()
            _fernet = Fernet(_key_bytes)
        return _key_bytes


def _get_fernet() -> Fernet:
    global _fernet, _key_bytes
    with _KEY_LOCK:
        if _fernet is None:
            _key_bytes = _load_or_create_key()
            _fernet = Fernet(_key_bytes)
        return _fernet


def _get_existing_fernet() -> Fernet:
    """Return a Fernet instance using ONLY an existing key (never auto-creates).

    Prevents silently generating a brand-new mismatched key when an encrypted
    database is opened without its original `data/.app_key`.
    """
    global _fernet, _key_bytes
    with _KEY_LOCK:
        if _fernet is not None and _key_bytes is not None:
            return _fernet
        _key_bytes = _read_existing_key()
        _fernet = Fernet(_key_bytes)
        return _fernet


def existing_key_digest() -> bytes:
    """Fingerprint the existing cached key after checking its durable identity.

    Never creates a key. This is in-process evidence only; do not log it or
    persist it as a substitute for validating individual ciphertext records.
    """
    with _KEY_LOCK:
        _get_existing_fernet()
        disk_key = _read_existing_key()
        if _key_bytes != disk_key:
            raise SecretStorageError("App encryption key changed during the process lifetime; restart before writing.")
        return hashlib.sha256(disk_key).digest()


# A Fernet token is URL-safe base64 of a 0x80 version byte, an 8-byte
# timestamp, a 16-byte IV, at least one 16-byte AES block and a 32-byte HMAC.
_FERNET_VERSION = 0x80
_FERNET_OVERHEAD = 1 + 8 + 16 + 32
_FERNET_MIN_BYTES = _FERNET_OVERHEAD + 16


def is_fernet_shaped(value: Any) -> bool:
    """Whether an `enc:` value is structurally a Fernet token.

    Text that only starts with the marker cannot be ciphertext under any key.
    Shape says nothing about which key produced a token.
    """
    if not is_encrypted(value):
        return False
    try:
        raw = base64.urlsafe_b64decode(value[len(_PREFIX):].encode("ascii"))
    except (binascii.Error, TypeError, ValueError):
        return False
    return (
        len(raw) >= _FERNET_MIN_BYTES
        and (len(raw) - _FERNET_OVERHEAD) % 16 == 0
        and raw[0] == _FERNET_VERSION
    )


def _is_active_ciphertext(value: str) -> bool:
    """Whether `value` decrypts under the key already in use (never creates one)."""
    if not is_fernet_shaped(value):
        return False
    try:
        _get_existing_fernet().decrypt(value[len(_PREFIX):].encode("ascii"))
    except (InvalidToken, SecretStorageError):
        return False
    return True


def encrypt(plaintext: str) -> str:
    """Encrypt a string. Empty input passes through.

    Ciphertext the active key decrypts passes through unchanged, so
    re-encrypting is a no-op. Any other text is encrypted, including input
    that merely starts with the `enc:` marker: storing that verbatim would let
    ordinary input (a typed password) masquerade as ciphertext.
    """
    if not plaintext:
        return plaintext or ""
    if plaintext.startswith(_PREFIX) and _is_active_ciphertext(plaintext):
        return plaintext
    token = _get_fernet().encrypt(plaintext.encode("utf-8")).decode("ascii")
    return _PREFIX + token


def decrypt(value: str) -> str:
    """Decrypt an `enc:`-prefixed value. Plaintext (legacy) passes
    through unchanged. Returns "" on decryption failure so legacy optional
    fields degrade to unconfigured rather than crashing."""
    if not value:
        return value or ""
    if not value.startswith(_PREFIX):
        return value
    try:
        return _get_existing_fernet().decrypt(value[len(_PREFIX):].encode("ascii")).decode("utf-8")
    except (InvalidToken, SecretStorageError):
        logger.error("Failed to decrypt stored secret: wrong key, missing key, or corrupt token")
        return ""
    except Exception as exc:
        logger.error("Decrypt failure (%s)", type(exc).__name__)
        return ""


def decrypt_strict(value: str, *, context: str = "secret") -> str:
    """Strictly decrypt an `enc:`-prefixed value without silent fallback.

    Plaintext (legacy pre-migration) values pass through unchanged.
    Missing keys, wrong/rotated keys, or malformed ciphertext raise
    `SecretDecryptionError` with an operator-actionable message and never
    include secret material or raw tokens in logs or exceptions.
    """
    if not value:
        return value or ""
    if not isinstance(value, str):
        raise SecretDecryptionError(f"Stored {context} value has invalid type ({type(value).__name__})")
    if not value.startswith(_PREFIX):
        return value
    token_body = value[len(_PREFIX):]
    if not token_body:
        raise SecretDecryptionError(
            f"Stored {context} ciphertext is empty or truncated; restore backup or repair row."
        )
    try:
        fernet = _get_existing_fernet()
    except SecretStorageError as exc:
        raise SecretDecryptionError(
            f"Cannot decrypt {context}: encryption key unavailable at {_KEY_PATH}. "
            "Restore the original key file or rotate credentials explicitly."
        ) from exc
    try:
        return fernet.decrypt(token_body.encode("ascii")).decode("utf-8")
    except InvalidToken as exc:
        raise SecretDecryptionError(
            f"Cannot decrypt {context}: wrong encryption key or corrupted ciphertext. "
            f"Verify {_KEY_PATH} matches this database or restore from backup."
        ) from exc
    except Exception as exc:
        raise SecretDecryptionError(
            f"Cannot decrypt {context}: malformed encrypted payload ({type(exc).__name__})."
        ) from exc


def encrypt_json(data: dict[str, Any] | None) -> str:
    """Serialize and encrypt a JSON object dict for at-rest storage.

    Empty dicts and None serialize as `"{}"` (no secret material to encrypt and
    avoids unnecessary key reads for headerless sessions). Non-empty dicts are
    canonicalized and Fernet-encrypted with the `enc:` prefix.
    """
    if data is None:
        return "{}"
    if not isinstance(data, dict):
        raise SecretStorageError(f"Expected dict for encrypted JSON storage, got {type(data).__name__}")
    if not data:
        return "{}"
    serialized = json.dumps(data, separators=(",", ":"), sort_keys=True)
    return encrypt(serialized)


def decrypt_json_strict(value: Any, *, context: str = "session.headers") -> dict[str, Any]:
    """Strictly decode and decrypt an `EncryptedJSON` column value to a dict.

    Supports:
    - `None` / `""` -> `{}`
    - Legacy pre-migration `dict` (from native JSON column drivers) -> `dict(value)`
    - Legacy pre-migration plaintext JSON string -> parsed `dict`
    - Encrypted `enc:...` string -> strictly decrypted JSON `dict`

    Raises `SecretDecryptionError` on missing/wrong key, corrupt ciphertext,
    invalid JSON, or non-dict payloads. Never logs plaintext or raw ciphertext.
    """
    if value is None or value == "":
        return {}
    if isinstance(value, dict):
        return dict(value)
    if not isinstance(value, str):
        raise SecretDecryptionError(
            f"Stored {context} has unsupported type ({type(value).__name__})"
        )
    raw_json = decrypt_strict(value, context=context) if is_encrypted(value) else value
    try:
        parsed = json.loads(raw_json)
    except Exception as exc:
        raise SecretDecryptionError(
            f"Stored {context} is not valid JSON ({type(exc).__name__})"
        ) from exc
    if parsed is None:
        return {}
    if not isinstance(parsed, dict):
        raise SecretDecryptionError(
            f"Stored {context} must decode to a JSON object, got {type(parsed).__name__}"
        )
    return parsed


def reencrypt_value(
    value: str,
    *,
    old_key: bytes,
    new_key: bytes,
    context: str = "secret",
) -> str:
    """Re-encrypt an `enc:` value from `old_key` to `new_key` with strict verification."""
    if not value or not is_encrypted(value):
        return value
    old_f = Fernet(_validate_key_bytes(old_key))
    new_f = Fernet(_validate_key_bytes(new_key))
    try:
        plain = old_f.decrypt(value[len(_PREFIX):].encode("ascii"))
    except InvalidToken as exc:
        raise SecretDecryptionError(
            f"Cannot rotate {context}: old key failed to decrypt stored ciphertext"
        ) from exc
    return _PREFIX + new_f.encrypt(plain).decode("ascii")


def is_encrypted(value: str) -> bool:
    return isinstance(value, str) and bool(value) and value.startswith(_PREFIX)
