"""Connection-mode containment on real, private SQLite pooled leases."""
import asyncio
import sqlite3
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.pool import QueuePool

from src.agent_runtime.durability.contracts import Conflict, OutcomeUnknown, digest
from src.agent_runtime.durability.store import ExecutionStore
from tests.test_hv2_lane_a_store import active, request, setup  # noqa: F401

DIGEST = digest({"answer": "connection-mode regression"})
HAS_AUTOCOMMIT = hasattr(sqlite3, "LEGACY_TRANSACTION_CONTROL")


def count(path, table):
    conn = sqlite3.connect(path)
    try:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    finally:
        conn.close()


def unlocked(path):
    conn = sqlite3.connect(path, timeout=0.2)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("ROLLBACK")
    finally:
        conn.close()


def verify(conn, ref, owner, session, expected):
    return conn.execute("SELECT 1 FROM messages WHERE id=? AND payload_digest=?", (ref, expected)).fetchone() is not None


def pool(setup, **kwargs):
    engine = create_engine("sqlite:///" + str(setup.path), poolclass=QueuePool,
                           pool_size=1, max_overflow=0, **kwargs)
    return engine, ExecutionStore(engine.raw_connection, **setup.kwargs)


@pytest.mark.skipif(not HAS_AUTOCOMMIT, reason="Python 3.12+ connection modes")
@pytest.mark.parametrize("mode", [True, False])
@pytest.mark.parametrize("pooled", [True, False])
def test_nonlegacy_factory_refused_without_admission(setup, mode, pooled):
    engine = None
    if pooled:
        engine, store = pool(setup)
        # Apply the unsupported factory mode after application connect hooks;
        # the WAL hook itself cannot run inside PEP 249's implicit transaction.
        event.listen(engine, "checkout", lambda raw, record, proxy: setattr(raw, "autocommit", mode))
    else:
        store = ExecutionStore(lambda: sqlite3.connect(setup.path, autocommit=mode), **setup.kwargs)
    try:
        with pytest.raises(Conflict):
            store.admit(setup.authority, "invalid-mode", request())
        assert not store._tickets
        assert count(setup.path, "b2_executions") == 0
        unlocked(setup.path)
    finally:
        if engine is not None:
            engine.dispose()


@pytest.mark.parametrize("isolation", [None, "", "DEFERRED", "IMMEDIATE"])
def test_legitimate_pool_modes_acknowledge_persisted_admission(setup, isolation):
    engine, store = pool(setup, connect_args={"isolation_level": isolation})
    try:
        admission = store.admit(setup.authority, "valid-mode", request())
        assert admission.created and admission.ticket is not None
        assert count(setup.path, "b2_executions") == 1
        lease = engine.raw_connection()
        try:
            assert not lease.driver_connection.in_transaction
            assert lease.driver_connection.isolation_level == isolation
        finally:
            lease.close()
        unlocked(setup.path)
    finally:
        engine.dispose()


@pytest.mark.skipif(not HAS_AUTOCOMMIT, reason="Python 3.12+ connection modes")
@pytest.mark.parametrize("variant", ["swallowed_autocommit", "unhooked_replacement", "isolation", "cancel"])
def test_callback_mode_violation_restores_pool_and_withholds_save(setup, variant):
    engine, store = pool(setup)
    try:
        cursor, ticket, _, _ = active(SimpleNamespace(**{**vars(setup), "store": store}))
        def write(conn, key):
            conn.execute("INSERT INTO messages VALUES (?,?,?,?)", (key, "s1", "owner", DIGEST))
            if variant == "unhooked_replacement":
                conn.set_authorizer(None)
                conn.autocommit = True  # An actual commit cannot be undone.
                conn.autocommit = False
            elif variant == "isolation":
                conn.isolation_level = "EXCLUSIVE"
            else:
                try:
                    conn.autocommit = True
                except sqlite3.Error:
                    pass
                if variant == "cancel":
                    raise asyncio.CancelledError()
            return key
        with pytest.raises(asyncio.CancelledError if variant == "cancel" else OutcomeUnknown):
            store.save_in_transaction(cursor, ticket, result_key="r1", payload_digest=DIGEST,
                                      write=write, verify=verify)
        assert store.poisoned
        assert count(setup.path, "b2_result_saves") == 0
        conn = sqlite3.connect(setup.path)
        try:
            assert conn.execute("SELECT COUNT(*) FROM b2_events WHERE kind='result_saved'").fetchone()[0] == 0
        finally:
            conn.close()
        assert count(setup.path, "messages") == (variant == "unhooked_replacement")
        lease = engine.raw_connection()
        try:
            raw = lease.driver_connection
            assert not raw.in_transaction
            assert raw.autocommit == sqlite3.LEGACY_TRANSACTION_CONTROL
            assert raw.isolation_level == ""
        finally:
            lease.close()
        unlocked(setup.path)
        with pytest.raises(OutcomeUnknown):
            store.admit(setup.authority, "cannot-recover-by-admission", request())
    finally:
        engine.dispose()


class BrokenRollback(sqlite3.Connection):
    fail_rollback = False

    def execute(self, sql, *args, **kwargs):
        if self.fail_rollback and sql == "ROLLBACK":
            raise sqlite3.OperationalError("injected rollback failure")
        return super().execute(sql, *args, **kwargs)


@pytest.mark.parametrize("cancel", [True, False])
def test_failed_cleanup_retires_pool_driver_and_preserves_exception(setup, cancel):
    engine, store = pool(setup, creator=lambda: sqlite3.connect(setup.path, factory=BrokenRollback))
    try:
        cursor, ticket, _, _ = active(SimpleNamespace(**{**vars(setup), "store": store}))
        seen = []
        def write(conn, key):
            seen.append(conn)
            conn.execute("INSERT INTO messages VALUES (?,?,?,?)", (key, "s1", "owner", DIGEST))
            conn.fail_rollback = True
            if cancel:
                raise asyncio.CancelledError()
            raise ValueError("callback failed")
        with pytest.raises(asyncio.CancelledError if cancel else ValueError):
            store.save_in_transaction(cursor, ticket, result_key="r1", payload_digest=DIGEST,
                                      write=write, verify=verify)
        assert store.poisoned
        assert count(setup.path, "b2_result_saves") == count(setup.path, "messages") == 0
        unlocked(setup.path)
        lease = engine.raw_connection()
        try:
            assert lease.driver_connection is not seen[0]
            assert not lease.driver_connection.in_transaction
        finally:
            lease.close()
        with pytest.raises(sqlite3.ProgrammingError):
            seen[0].execute("SELECT 1")
    finally:
        engine.dispose()


def test_close_failure_withholds_committed_admission_and_retires_lease(setup):
    engine, store = pool(setup)
    class Lease:
        def __init__(self):
            self.lease = engine.raw_connection()
            self.driver_connection = self.lease.driver_connection
            self.retired = False
        def close(self):
            raise OSError("injected return failure")
        def invalidate(self):
            self.retired = True
            self.lease.invalidate()
    seen = []
    def factory():
        seen.append(Lease())
        return seen[-1]
    store.factory = factory
    try:
        with pytest.raises(OutcomeUnknown):
            store.admit(setup.authority, "close-failed", request())
        assert store.poisoned and not store._tickets and seen[0].retired
        assert count(setup.path, "b2_executions") == 1  # committed, acknowledgment withheld
        unlocked(setup.path)
    finally:
        engine.dispose()


class BrokenRestore(sqlite3.Connection):
    fail_restore = False

    def __setattr__(self, name, value):
        if self.fail_restore and name == "autocommit" and value == sqlite3.LEGACY_TRANSACTION_CONTROL:
            raise sqlite3.OperationalError("injected mode restoration failure")
        return super().__setattr__(name, value)


@pytest.mark.skipif(not HAS_AUTOCOMMIT, reason="Python 3.12+ connection modes")
def test_failed_mode_restore_retires_driver_instead_of_returning_mutated_lease(setup):
    engine, store = pool(setup, creator=lambda: sqlite3.connect(setup.path, factory=BrokenRestore))
    try:
        cursor, ticket, _, _ = active(SimpleNamespace(**{**vars(setup), "store": store}))
        seen = []
        def write(conn, key):
            seen.append(conn)
            conn.execute("INSERT INTO messages VALUES (?,?,?,?)", (key, "s1", "owner", DIGEST))
            try:
                conn.autocommit = True
            except sqlite3.Error:
                pass
            conn.fail_restore = True
            return key
        with pytest.raises(OutcomeUnknown):
            store.save_in_transaction(cursor, ticket, result_key="r1", payload_digest=DIGEST,
                                      write=write, verify=verify)
        assert store.poisoned
        assert count(setup.path, "b2_result_saves") == count(setup.path, "messages") == 0
        unlocked(setup.path)
        lease = engine.raw_connection()
        try:
            assert lease.driver_connection is not seen[0]
            assert lease.driver_connection.autocommit == sqlite3.LEGACY_TRANSACTION_CONTROL
            assert not lease.driver_connection.in_transaction
        finally:
            lease.close()
    finally:
        engine.dispose()
