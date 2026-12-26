"""Shared reading and guarded replacement for optional persistent JSON stores.

Absence and truly empty files are distinct from unrecognized persistent data.
A malformed store is never interpreted as an empty configuration by a writer.
"""
import json
import logging
import os
import stat
from pathlib import Path


class OptionalJSONError(ValueError):
    """The existing store cannot safely be read or replaced."""


def _read_regular_bytes(path: Path) -> bytes | None:
    """Read an existing regular leaf file, distinguishing absence from damage."""
    try:
        before = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(before.st_mode):
        raise ValueError("store must be a regular non-symlink file")

    # O_NONBLOCK prevents a swapped FIFO from blocking before fstat.
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    flags |= getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags)
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(before, opened):
            raise ValueError("store changed during inspection")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            payload = handle.read()
        after = os.fstat(fd)
        if (
            not os.path.samestat(after, path.lstat())
            or opened.st_size != after.st_size
            or opened.st_mtime_ns != after.st_mtime_ns
        ):
            raise ValueError("store changed during inspection")
        return payload
    finally:
        os.close(fd)


def _unique_object(pairs):
    """JSON writers emit unique keys; duplicates make secret state ambiguous."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def read_optional_json(path, root_type=dict, *, warn_empty=False, store=None):
    """Read the exact regular file; missing/whitespace-only means empty."""
    try:
        payload = _read_regular_bytes(Path(path))
        if payload is None:
            return root_type()
        if not payload.strip():
            if warn_empty:
                logging.getLogger(__name__).warning(
                    "Optional JSON store %s is empty; restore it from backup if data was expected.",
                    path,
                )
            return root_type()
        data = json.loads(payload.decode("utf-8"), object_pairs_hook=_unique_object)
        if not isinstance(data, root_type):
            raise ValueError("unexpected root type")
        _validate_store(store, data)
        return data
    except OptionalJSONError:
        raise
    except (OSError, ValueError, RecursionError) as exc:
        raise OptionalJSONError(
            f"Cannot inspect JSON store {path} ({type(exc).__name__}); "
            "preserve the original and restore a verified regular JSON file."
        ) from None


def write_optional_json(path, data, *, root_type=dict, store=None, **kwargs):
    """Reject damaged or unsafe destinations rather than overwrite with defaults."""
    from core.atomic_io import atomic_write_json

    read_optional_json(path, root_type, store=store)
    if not isinstance(data, root_type):
        raise OptionalJSONError("Unexpected JSON store root type")
    _validate_store(store, data)
    kwargs["reject_symlink"] = True
    atomic_write_json(str(path), data, **kwargs)


def inspect_store_credentials(store, data):
    """Recognize credential fields, retaining candidates in malformed reserved subtrees.

    Generic preference data is not a credential namespace. Malformed reserved
    subtrees can contain real ciphertext and must not be silently skipped.
    """
    values = []
    problems = set()

    def malformed(context, value):
        problems.add(context)
        pending = [value]
        while pending:
            current = pending.pop()
            if isinstance(current, str):
                values.append((context, current))
            elif isinstance(current, dict):
                pending.extend(current.values())
            elif isinstance(current, list):
                pending.extend(current)

    def secret(context, value):
        if isinstance(value, str):
            values.append((context, value))
        elif value is not None:
            malformed(context, value)

    def caldav(prefs):
        legacy = prefs.get("caldav")
        if isinstance(legacy, dict):
            secret("prefs.caldav.password", legacy.get("password"))
        elif legacy is not None:
            malformed("prefs.caldav", legacy)
        accounts = prefs.get("caldav_accounts")
        if isinstance(accounts, list):
            for account in accounts:
                if isinstance(account, dict):
                    secret("prefs.caldav_accounts[].password", account.get("password"))
                else:
                    malformed("prefs.caldav_accounts[]", account)
        elif accounts is not None:
            malformed("prefs.caldav_accounts", accounts)

    if store == "integrations":
        for item in data:
            if isinstance(item, dict):
                secret("integrations[].api_key", item.get("api_key"))
            else:
                malformed("integrations[]", item)
    elif store == "vault":
        secret("vault.session", data.get("session"))
    elif store == "settings":
        secret("settings.carddav_password", data.get("carddav_password"))
    elif store == "embedding":
        secret("embedding.api_key", data.get("api_key"))
    elif store == "cookbook":
        env = data.get("env")
        if isinstance(env, dict):
            secret("cookbook.env.hfToken", env.get("hfToken"))
        elif env is not None:
            malformed("cookbook.env", env)
    elif store == "prefs":
        caldav(data)
        users = data.get("_users")
        if isinstance(users, dict):
            for prefs in users.values():
                if isinstance(prefs, dict):
                    caldav(prefs)
                else:
                    malformed("prefs._users[]", prefs)
        elif "_users" in data:
            malformed("prefs._users", users)
    else:
        raise ValueError("Unknown optional credential store")
    return values, problems


def _validate_store(store, data):
    if store is not None:
        _, problems = inspect_store_credentials(store, data)
        if problems:
            raise OptionalJSONError(
                "Invalid stored credential shape at " + ", ".join(sorted(problems))
                + "; preserve the original and repair it offline."
            )
