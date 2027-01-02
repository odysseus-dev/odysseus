"""Private, per-worker access policies. Missing or invalid policies deny access."""

from dataclasses import dataclass, field
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import stat
from tempfile import NamedTemporaryFile
import unicodedata


@dataclass(frozen=True, slots=True)
class Policy:
    mode: str
    revision: str
    salt: bytes = field(default=b"", repr=False)
    digest: bytes = field(default=b"", repr=False)


UNSET = Policy("unset", "")


def _path(state, wid):
    if not isinstance(wid, str) or not re.fullmatch(r"[0-9a-f]{24}", wid):
        raise ValueError("Invalid workspace ID")
    return state / f"{wid}.access"


def _check_state(state):
    info = state.lstat()
    if not stat.S_ISDIR(info.st_mode) or (os.name == "posix" and
            (info.st_uid != os.geteuid() or info.st_mode & 0o022)):
        raise ValueError("Expected a private worker state directory.")


def _private_file(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or
            (os.name == "posix" and (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600))):
        raise ValueError("Expected a private, unlinked access file with mode 0600.")
    return info


def _contents(path):
    info = _private_file(path)
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as stream:
        if not os.path.samestat(info, os.fstat(fd)) or info.st_size > 1024:
            raise ValueError("Invalid access file.")
        return stream.read(1024)


def _unique_keys(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate access fields.")
    return fields


def read(state: Path, wid: str) -> Policy:
    path = _path(state, wid)
    try:
        _check_state(state)
        data = json.loads(_contents(path), object_pairs_hook=_unique_keys)
        revision = data["revision"]
        if not re.fullmatch(r"[a-f0-9]{32}", revision):
            return UNSET
        if data["mode"] in ("builtin", "public") and set(data) == {"mode", "revision"}:
            return Policy(data["mode"], revision)
        if (data["mode"] == "password" and set(data) == {"mode", "revision", "salt", "digest"}
                and re.fullmatch(r"[a-f0-9]{32}", data["salt"])
                and re.fullmatch(r"[a-f0-9]{64}", data["digest"])):
            return Policy("password", revision, bytes.fromhex(data["salt"]), bytes.fromhex(data["digest"]))
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return UNSET


def mode(state: Path, wid: str) -> str:
    return read(state, wid).mode


def _save(path, mode, **fields):
    _check_state(path.parent)
    try:
        _private_file(path)
    except FileNotFoundError:
        pass
    temporary = NamedTemporaryFile(mode="w", dir=path.parent, delete=False)
    try:
        with temporary:
            json.dump(dict(mode=mode, revision=secrets.token_hex(16), **fields), temporary)
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary.name, path)
    finally:
        Path(temporary.name).unlink(missing_ok=True)


def set_builtin(state: Path, wid: str) -> None:
    _save(_path(state, wid), "builtin")


def set_public(state: Path, wid: str) -> None:
    _save(_path(state, wid), "public")


def _valid(password):
    return (isinstance(password, str) and 15 <= len(password) <= 128 and not password.isspace()
            and all(unicodedata.category(c) not in ("Cc", "Cs") for c in password))


def _derive(password, salt):
    return hashlib.scrypt(password, salt=salt, n=131072, r=8, p=1, dklen=32, maxmem=256 * 1024 * 1024)


def set_password(state: Path, wid: str, password: str) -> None:
    path = _path(state, wid)
    _check_state(state)
    if not _valid(password):
        raise ValueError("Use 15–128 characters with at least one non-space and no control characters.")
    raw = password.encode("utf-8")
    try:
        owner = _contents(state / "public-password")
    except FileNotFoundError:
        pass
    else:
        if hmac.compare_digest(raw, owner.rstrip(b"\r\n")):
            raise ValueError("Choose a password different from the owner password.")
    salt = secrets.token_bytes(16)
    _save(path, "password", salt=salt.hex(), digest=_derive(raw, salt).hex())


def verify(policy: Policy, password: str) -> bool:
    if policy.mode != "password" or not _valid(password) or len(policy.salt) != 16 or len(policy.digest) != 32:
        return False
    return hmac.compare_digest(policy.digest, _derive(password.encode("utf-8"), policy.salt))
