"""Containment of trusted-callback transaction control in one store transaction.

The store owns exactly one ``BEGIN IMMEDIATE ... COMMIT`` per operation. History,
session-binding, revalidation and verification callbacks run inside it and must
not commit, roll back, open or release savepoints, or replace the transaction.
Two independent mechanisms enforce that, neither of which relies on the
callback behaving:

* Prevention. While a callback runs, a SQLite authorizer denies every
  transaction-control statement and records the attempt, so a callback that
  swallows the resulting error is still reported afterwards. A denied COMMIT
  leaves the original transaction and its uncommitted writes intact.
* Identity. A randomly named sentinel savepoint is opened right after BEGIN.
  RELEASE/SAVEPOINT on that name after each callback fails if the transaction
  was ended or replaced (for example commit followed by a new BEGIN) by any
  means, including a callback that removed the authorizer. ``in_transaction``
  alone cannot distinguish such a replacement from the original.

Trusted callbacks are trusted in-process code, not sandboxed code. This guard
turns accidental or negligent transaction control into a prevented, reported
violation; it does not claim to stop a callback that deliberately defeats SQLite
statement preparation hooks and also reconstructs the sentinel name. A violation
means the caller must poison the writer and issue no acknowledgment.
"""
from __future__ import annotations

import sqlite3
from uuid import uuid4

_CONTROL_ACTIONS = frozenset({sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_SAVEPOINT})


class TransactionGuard:
    """Per-transaction guard bound to the store's exclusive DBAPI connection."""

    def __init__(self, connection: sqlite3.Connection):
        self.connection = connection
        self.mode = getattr(connection, "autocommit", None)
        self.isolation = connection.isolation_level
        self.sentinel = "b2_txn_" + uuid4().hex
        self.denied: list[tuple[str, str | None]] = []
        connection.execute(f"SAVEPOINT {self.sentinel}")

    def _authorize(self, action, first, second, database, source):
        if action in _CONTROL_ACTIONS:
            self.denied.append((str(first), None if second is None else str(second)))
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def arm(self) -> None:
        self.connection.set_authorizer(self._authorize)

    def disarm(self) -> None:
        try:
            self.connection.set_authorizer(None)
        except sqlite3.Error:
            pass  # A closed connection is reported by problem().

    def problem(self, *, keep_sentinel: bool = True) -> str | None:
        """Describe contract violation, or None if the original transaction stands.

        Must be called with the authorizer disarmed. With ``keep_sentinel`` the
        sentinel savepoint is re-created for the next callback; the final check
        before COMMIT releases it instead.
        """
        if self.denied:
            attempts = ", ".join(f"{a}{'' if b is None else ' ' + b}" for a, b in self.denied)
            return f"Trusted callback attempted transaction control ({attempts}); no acknowledgment"
        try:
            if (getattr(self.connection, "autocommit", None) != self.mode
                    or self.connection.isolation_level != self.isolation):
                return "Trusted callback changed connection transaction mode; no acknowledgment"
            if not self.connection.in_transaction:
                return "Trusted callback ended the caller-owned transaction; no acknowledgment"
            self.connection.execute(f"RELEASE {self.sentinel}")
            if keep_sentinel:
                self.connection.execute(f"SAVEPOINT {self.sentinel}")
        except sqlite3.Error:
            return "Trusted callback replaced or invalidated the caller-owned transaction; no acknowledgment"
        return None
