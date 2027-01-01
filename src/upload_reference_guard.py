"""Serialize deletion with durable upload-reference transactions.

The per-owner lock is separate from the index lock: no SQL query is made
while holding the index lock. Writers try a shared lock without blocking
the request loop. Deletion holds an exclusive lock on the same owner.
"""
from __future__ import annotations

import contextlib
import hashlib
import os
import stat

from sqlalchemy import event
from sqlalchemy.orm import Session

_SESSION_LEASES = "_odysseus_upload_reference_leases"


class UploadReferenceBusy(RuntimeError):
    """An upload reference transaction or deletion owns this partition."""


def owner_lock_key(root, owner):
    return os.path.realpath(root), str(owner or "").strip().lower()


@contextlib.contextmanager
def owner_reference_lock(root, owner, *, exclusive):
    root, owner = owner_lock_key(root, owner)
    digest = hashlib.sha256(owner.encode("utf-8")).hexdigest()
    directory = os.path.join(root, ".reference-locks")
    os.makedirs(directory, mode=0o700, exist_ok=True)
    status = os.lstat(directory)
    if (not stat.S_ISDIR(status.st_mode)
            or bool(getattr(status, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))):
        raise UploadReferenceBusy("Upload reference lock directory is unsafe")
    path = os.path.join(directory, digest + ".lock")
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    locked = False
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise UploadReferenceBusy("Upload reference lock is not a regular file")
        try:
            if os.name == "nt":
                # Windows byte-range locks are conservatively exclusive even
                # for writers. Nonblocking acquisition avoids event-loop stalls.
                import msvcrt
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"0")
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
                fcntl.flock(fd, mode | fcntl.LOCK_NB)
            locked = True
        except OSError as exc:
            raise UploadReferenceBusy("Upload references are busy; retry the operation") from exc
        yield
    finally:
        try:
            if locked:
                if os.name == "nt":
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _release_on_transaction_end(session, transaction):
    if transaction.parent is None:
        for lease in session.info.pop(_SESSION_LEASES, {}).values():
            lease.__exit__(None, None, None)


def hold_reference_until_transaction_end(db, root, owner):
    """Attach a lease to the actual SQLAlchemy transaction, including rollback.

    Nested flush/savepoint completion must not release an outer transaction's
    lease. Session.close() also ends the outer transaction.
    """
    if not isinstance(db, Session):
        raise TypeError("A real SQLAlchemy Session is required for a durable upload reservation")
    key = owner_lock_key(root, owner)
    leases = db.info.setdefault(_SESSION_LEASES, {})
    if key in leases:
        return
    if not event.contains(db, "after_transaction_end", _release_on_transaction_end):
        event.listen(db, "after_transaction_end", _release_on_transaction_end)
    if not db.in_transaction():
        db.begin()
    lease = owner_reference_lock(root, owner, exclusive=False)
    lease.__enter__()
    leases[key] = lease


async def run_upload_lifecycle(request, owner, upload_handler, operation, *args):
    """Run a complete upload/import on one worker under existing auth guards.

    The auth lifecycle lock is thread-owned and must not span an await.
    Keep the file save and any derived-document/gallery commit in the same
    admitted owner lifecycle, including synchronous conversion work.
    """
    from fastapi import HTTPException
    from starlette.concurrency import run_in_threadpool
    from core.note_writes import NotePermissionRevoked

    state = getattr(getattr(request, "app", None), "state", None)
    manager = getattr(state, "auth_manager", None)
    guard = getattr(manager, "account_mutation_guard", None)
    stamps = {}
    if owner:
        stamp = getattr(getattr(request, "state", None), "owner_created", None)
        get_stamp = getattr(manager, "get_user_created_stamp", None)
        if stamp is None and callable(get_stamp):
            stamp = get_stamp(owner)
        if stamp is not None:
            stamps[owner] = stamp

    def execute():
        scope = getattr(upload_handler, "synchronous_upload_scope", None)
        with contextlib.ExitStack() as stack:
            if owner and callable(guard):
                stack.enter_context(guard(actor=owner, owner=owner, user_creation_stamps=stamps))
            if callable(scope):
                stack.enter_context(scope(owner))
            # The owner fence also spans cross-process uploads. Recheck
            # identity after acquiring it, not just before the lock.
            if owner and callable(guard):
                stack.enter_context(guard(actor=owner, owner=owner, user_creation_stamps=stamps))
            return operation(*args)

    try:
        return await run_in_threadpool(execute)
    except NotePermissionRevoked as exc:
        raise HTTPException(exc.status_code, exc.message) from exc
    except UploadReferenceBusy as exc:
        raise HTTPException(409, "Account upload cleanup in progress; retry later") from exc
