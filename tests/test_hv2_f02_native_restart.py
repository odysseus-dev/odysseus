"""Exercise the app-owned native writer across shutdown and process death."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
from threading import Event, local

import pytest

ROOT = Path(__file__).resolve().parents[1]


def run_case(path, mode):
    env = {
        **os.environ,
        "ODYSSEUS_BROWSER_AUTO_INSTALL": "0",
        "ODYSSEUS_DATA_DIR": str(path),
        "DATABASE_URL": f"sqlite:///{path / 'app.db'}",
        "ODYSSEUS_CANONICAL_ENGINE_CANDIDATE": "true",
        "ODYSSEUS_INPROCESS_TASKS": "0",
        "ODYSSEUS_INPROCESS_POLLERS": "0",
        "ODYSSEUS_TOOL_INDEX_PREWARM": "0",
        "ODYSSEUS_STARTUP_WARMUPS": "0",
        "ODYSSEUS_MODEL_KEEPALIVE": "0",
    }
    return subprocess.run(
        [sys.executable, "-B", "-m", "tests.test_hv2_f02_native_restart", mode, str(path)],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
    )


@pytest.mark.skipif(os.name != "posix", reason="native ownership requires POSIX")
@pytest.mark.parametrize("cut", ["before-write", "after-commit"])
def test_real_native_execution_restart_preserves_fences(tmp_path, cut):
    (tmp_path / "effects").mkdir()
    killed = run_case(tmp_path, cut)
    assert killed.returncode == 72, killed.stdout + killed.stderr
    restart = run_case(tmp_path, "restart-" + cut)
    assert restart.returncode == 0, restart.stdout + restart.stderr


@pytest.mark.skipif(os.name != "posix", reason="native ownership requires POSIX")
def test_shutdown_joins_actual_native_writer(tmp_path):
    (tmp_path / "effects").mkdir()
    result = run_case(tmp_path, "shutdown")
    assert result.returncode == 0, result.stdout + result.stderr


def reject_network(*args, **kwargs):
    raise AssertionError("F-02 native test attempted network access")


async def run_app(mode, path):
    from sqlalchemy import event as sql_event

    import app as application
    from core import database
    from src import llm_core
    from src.agent_runtime import document_creation
    from src.agent_runtime.durability.contracts import Conflict
    from src.agent_runtime.invocation import current_invocation
    from src.agent_runtime.native_lifecycle import NativeArbitrationConfig
    from src.agent_runtime.resource_arbitration import ArbitrationLimits, ResourceArbitrationUnavailable
    from tests.test_hv2_b5_l_original_owner import reached
    from tests.test_hv2_integration_canonical_runtime import consume, event
    from tests.test_hv2_native_document_concurrency import (
        PROMPT, counts, document_turn, output_ids, project_session,
    )

    async def no_op(*args, **kwargs):
        pass

    arguments = {}

    async def model(**options):
        if any(message["role"] == "tool" for message in options["messages"]):
            yield event({"delta": "Created."})
        else:
            yield event({"type": "tool_calls", "calls": [{
                "id": "native-create",
                "name": "create_document",
                "arguments": arguments[current_invocation().journal_invocation_id],
            }]})
        yield "data: [DONE]\n\n"

    server = application.app
    config = NativeArbitrationConfig(path / "effects", ArbitrationLimits(2, 2, 1, 1), 100)
    manager = application.session_manager
    server.state._native_arbitration_config = config
    real_commit = document_creation.commit_document_creation
    writer_entered = Event()
    allow_writer_begin = Event()
    writer_contended = Event()
    writer = local()

    def trace_native_begin(connection, _cursor, statement, *_):
        if statement == "BEGIN IMMEDIATE" and getattr(writer, "active", False):
            raw = connection.connection.driver_connection
            raw.set_trace_callback(lambda sql: writer_contended.set() if sql == "BEGIN IMMEDIATE" else None)

    def clear_trace(connection, _cursor, statement, *_):
        if statement == "BEGIN IMMEDIATE" and getattr(writer, "active", False):
            connection.connection.driver_connection.set_trace_callback(None)

    def commit(prepared):
        if mode == "before-write":
            os._exit(72)
        if mode == "after-commit":
            real_commit(prepared)
            os._exit(72)
        writer.active = True
        writer_entered.set()
        try:
            assert allow_writer_begin.wait(15)
            return real_commit(prepared)
        finally:
            writer.active = False

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(application.mcp_manager, "connect_all_enabled", no_op)
        patch.setattr(application.task_scheduler, "ensure_defaults", no_op)
        patch.setattr("src.builtin_mcp.register_builtin_servers", no_op)
        patch.setattr("src.process_reaper.reap_orphans_at_startup", no_op)
        patch.setattr(llm_core, "stream_llm", model)
        if not mode.startswith("restart-"):
            patch.setattr(document_creation, "commit_document_creation", commit)

        if mode == "contender":
            with pytest.raises(Conflict, match="SQLite domain is already held"):
                async with server.router.lifespan_context(server):
                    pytest.fail("competing application published a native domain")
            assert getattr(server.state, "_native_arbitration", None) is None
            return

        async with server.router.lifespan_context(server):
            lifecycle = server.state._native_arbitration
            store = lifecycle.binding.store
            environment = (manager, database, store, store.evidence, path / "app.db")

            async def turn(key, *, source_id=None):
                with lifecycle.invocation() as binding:
                    holder, _ = document_turn(
                        (environment, arguments), key, source_id=source_id, _native_arbitration=binding,
                    )
                    return await consume(holder, messages=PROMPT)

            if mode.startswith("restart-"):
                await check_restart(mode, store, turn, counts, output_ids)
                return

            manager.create_session("s1", "Test", "http://inert", "model", owner="alice")
            project_session(environment, "s1", "alice", "alpha")
            if mode != "shutdown":
                await turn("original")
                raise AssertionError("Native writer never reached crash cut")

            contender = run_case(path, "contender")
            assert contender.returncode == 0, contender.stdout + contender.stderr

            def run_native_turn():
                return asyncio.run(turn("original"))

            sql_event.listen(database.engine, "before_cursor_execute", trace_native_begin)
            sql_event.listen(database.engine, "after_cursor_execute", clear_trace)
            try:
                with ThreadPoolExecutor(max_workers=1) as executor:
                    result = asyncio.wrap_future(executor.submit(run_native_turn))
                    try:
                        await reached(writer_entered.is_set)
                        with closing(sqlite3.connect(path / "app.db")) as lock:
                            lock.execute("BEGIN IMMEDIATE")
                            allow_writer_begin.set()
                            await reached(writer_contended.is_set)
                            shutdown_task = application._begin_runtime_shutdown()
                            assert shutdown_task is application._begin_runtime_shutdown()
                            await asyncio.sleep(0)
                            assert not shutdown_task.done() and not result.done()
                            (lease,) = lifecycle.binding.arbiter.unresolved_leases
                            assert lease.task.get_loop() is not asyncio.get_running_loop()
                            assert not lease.task.done()
                            with pytest.raises(ResourceArbitrationUnavailable):
                                with lifecycle.invocation():
                                    pytest.fail("shutdown admitted another invocation")
                            lock.rollback()
                    finally:
                        allow_writer_begin.set()

                    with pytest.raises(asyncio.CancelledError):
                        await result
            finally:
                sql_event.remove(database.engine, "before_cursor_execute", trace_native_begin)
                sql_event.remove(database.engine, "after_cursor_execute", clear_trace)
                assert await shutdown_task == 0
                assert not lifecycle.binding.arbiter.unresolved_leases
                with store.inspect_snapshot() as raw:
                    assert counts(raw) == (1, 1, 1)
                    assert raw.execute("SELECT evidence_refs FROM b2_operations").fetchone()[0]
        assert server.state._native_arbitration is None


async def check_restart(mode, store, turn, counts, output_ids):
    post_commit = mode == "restart-after-commit"
    original_count = int(post_commit)
    with store.inspect_snapshot() as raw:
        assert counts(raw) == (original_count,) * 3
        (source_id,) = raw.execute("SELECT id FROM chat_messages WHERE role='user'").fetchone()
        original = raw.execute(
            "SELECT grant_seq, entry_seq, dispatch_fence, evidence_refs FROM b2_operations"
        ).fetchone()
        assert all(original[:3])
        assert original[3] is None

    assert not output_ids(await turn("overlap", source_id=source_id))
    with store.inspect_snapshot() as raw:
        assert counts(raw) == (original_count,) * 3
        grants = raw.execute(
            "SELECT grant_seq, entry_seq, dispatch_fence, evidence_refs FROM b2_operations"
            " WHERE grant_seq IS NOT NULL"
        ).fetchall()
        assert grants == [original]
    assert len(output_ids(await turn("disjoint"))) == 1
    with store.inspect_snapshot() as raw:
        assert counts(raw) == (original_count + 1,) * 3


if __name__ == "__main__":
    with pytest.MonkeyPatch.context() as network:
        network.setattr(socket.socket, "connect", reject_network)
        network.setattr(socket.socket, "connect_ex", reject_network)
        network.setattr(socket, "create_connection", reject_network)
        asyncio.run(run_app(sys.argv[1], Path(sys.argv[2])))
