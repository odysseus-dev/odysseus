"""Admission and draining of in-process background work per account.

Background work that runs for an account outside a request (the email poll
pass that summarizes mail, imports calendar attachments and settles calendar
proposals) registers here for its whole duration. Account deletion and rename
first mark the username as draining, which refuses new admissions, and then
wait (deletion) or refuse (rename) while admitted work is still running. Only
after that do they take the account lifecycle write lock and purge or migrate
owner-scoped data, so a pass admitted under the old identity cannot write
after the purge or the migration and leave rows that a same-named account
created later would inherit.

The registry is per process. Work admitted here must still check the account
is active and capture its generation after registering (see
``src.email_calendar_settlement.admitted_owner_generation``); registering
first and checking second is what makes admission race-free against a
deletion that drains first and tombstones second.
"""
from __future__ import annotations

import contextlib
import threading
import time

DELETION_DRAIN_SECONDS = 30.0

_cond = threading.Condition()
_active: dict[str, int] = {}
_draining: dict[str, int] = {}


class AccountBusy(RuntimeError):
    """The account is draining, or admitted work did not finish in time."""


def _key(owner) -> str:
    return str(owner or "").strip().lower()


def account_generation_is_current(owner, generation) -> bool:
    """Check durable identity at a new operation boundary."""
    from core.auth import get_auth_manager
    from src.owner_identity import auth_disabled

    if auth_disabled() and generation is None:
        return True
    try:
        manager = get_auth_manager()
        if generation is None:
            return not manager.is_configured
        return manager.get_user_created_stamp(owner) == generation
    except Exception:
        return False


@contextlib.contextmanager
def admitted_account_operation(owner):
    """Register background work for ``owner``; refuse while it drains."""
    key = _key(owner)
    if not key:
        yield
        return
    with _cond:
        if _draining.get(key):
            raise AccountBusy("Account is being deleted or renamed")
        _active[key] = _active.get(key, 0) + 1
    try:
        yield
    finally:
        with _cond:
            remaining = _active.get(key, 1) - 1
            if remaining > 0:
                _active[key] = remaining
            else:
                _active.pop(key, None)
            _cond.notify_all()


@contextlib.contextmanager
def draining_account(owner, *, timeout: float):
    """Refuse new admissions for ``owner`` and wait for admitted work.

    Blocks the calling thread for at most ``timeout`` seconds; never call it
    with a nonzero timeout on the event loop. Raises AccountBusy, and stops
    draining, when work is still running at the deadline.
    """
    key = _key(owner)
    if not key:
        yield
        return
    deadline = time.monotonic() + max(0.0, timeout)
    with _cond:
        _draining[key] = _draining.get(key, 0) + 1
    try:
        with _cond:
            while _active.get(key):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AccountBusy("Background work for this account is still running")
                _cond.wait(remaining)
        yield
    finally:
        with _cond:
            depth = _draining.get(key, 1) - 1
            if depth > 0:
                _draining[key] = depth
            else:
                _draining.pop(key, None)


def active_operations(owner) -> int:
    """Number of admitted operations for ``owner`` (diagnostics and tests)."""
    with _cond:
        return _active.get(_key(owner), 0)
