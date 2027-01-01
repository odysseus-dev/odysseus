"""Real application-lifespan checks for opt-in native arbitration."""

import asyncio
from pathlib import Path
import subprocess
import sys
from threading import Event, Thread

import pytest

from tests.helpers.database import isolated_session_database


ROOT = Path(__file__).resolve().parents[1]


def _competing_process(database_path, effects_directory):
    code = r"""
import sys
from src.agent_runtime.durability.ownership import LocalDomainOwnership
try:
    LocalDomainOwnership.acquire(sys.argv[1], sys.argv[2], enabled=True)
except BlockingIOError:
    raise SystemExit(23)
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", code, str(database_path), str(effects_directory)],
        cwd=ROOT, capture_output=True, text=True, timeout=15,
    )
    return result


@pytest.mark.asyncio
async def test_real_lifespan_initializes_explicit_domain_and_retains_uncertain_lease(
        tmp_path, monkeypatch):
    import app as application
    from src import shutdown
    from src.agent_runtime.native_lifecycle import NativeArbitrationConfig
    from src.agent_runtime.resource_arbitration import (
        ArbitrationLimits, LeaseOwner, ResourceArbitrationUnavailable,
    )

    # Keep application route/lifespan orchestration real while making startup
    # and supporting transport boundaries inert for this offline contract test.
    monkeypatch.setattr(application, "_startup_event", _inert_startup)
    monkeypatch.setattr(application, "_startup_tasks", [], raising=False)
    monkeypatch.setattr(application, "upload_cleanup_task", None)
    monkeypatch.setattr(application.webhook_manager, "close", _inert_startup)
    monkeypatch.setattr(application.mcp_manager, "disconnect_all", _inert_startup)
    from src.agent_tools import web_tools
    monkeypatch.setattr(web_tools, "shutdown_private_browser_sessions", _inert_startup)

    from src import agent_runs
    monkeypatch.setattr(agent_runs, "stop_all_and_wait", _no_owner_work)
    close_calls = []

    async def close_resource(awaitable, **_kwargs):
        close_calls.append(awaitable)
        await awaitable
        return True

    monkeypatch.setattr(shutdown, "stop_runtime", _bounded_stop_runtime(shutdown.stop_runtime))
    monkeypatch.setattr(shutdown, "close_resource", close_resource)
    shutdown.reset()

    try:
        with isolated_session_database(tmp_path) as (_manager, db):
            engine = db.engine
            database_path = Path(engine.url.database)
            effects_directory = database_path.parent / "effects"
            effects_directory.mkdir()
            config = NativeArbitrationConfig(
                effects_directory,
                ArbitrationLimits(max_active=2, max_pending=2,
                                  max_active_per_attempt=1, max_pending_per_attempt=1),
                busy_timeout_ms=100,
            )
            _reset_app_native_state(monkeypatch, application.app, config)

            with engine.connect() as connection:
                before = {row[0] for row in connection.exec_driver_sql(
                    "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            assert not any(name.startswith("b2_") for name in before)

            unresolved_lifecycle = None
            async with application.app.router.lifespan_context(application.app):
                lifecycle = application.app.state._native_arbitration
                unresolved_lifecycle = lifecycle
                assert lifecycle is not None
                with pytest.raises(RuntimeError, match="fresh application process"):
                    async with application.app.router.lifespan_context(application.app):
                        pytest.fail("overlapping lifespan published a second binding")
                assert application.app.state._native_arbitration is lifecycle
                with engine.connect() as connection:
                    after = {row[0] for row in connection.exec_driver_sql(
                        "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                assert "b2_executions" in after

                competing = _competing_process(database_path, effects_directory)
                assert competing.returncode == 23, competing.stdout + competing.stderr

                entered = asyncio.Event()

                async def cancellable_owner():
                    with lifecycle.invocation():
                        entered.set()
                        await asyncio.Event().wait()

                pending_owner = asyncio.create_task(cancellable_owner())
                await asyncio.wait_for(entered.wait(), 2)

                acquired = asyncio.Event()
                lease_owner = LeaseOwner("lifecycle-attempt", 1, "lifecycle-action")

                async def leave_lease_unsettled():
                    with lifecycle.invocation():
                        lease = await lifecycle.binding.arbiter.acquire(
                            "lifecycle-document", (("document:lifecycle", "write"),), lease_owner,
                        )
                        acquired.set()
                        return lease

                lease_task = asyncio.create_task(leave_lease_unsettled())
                await asyncio.wait_for(acquired.wait(), 2)
                lease = await asyncio.wait_for(lease_task, 2)

                queued_started = asyncio.Event()

                async def queued_owner():
                    with lifecycle.invocation():
                        queued_started.set()
                        return await lifecycle.binding.arbiter.acquire(
                            "lifecycle-document",
                            (("document:lifecycle", "write"),),
                            LeaseOwner("queued-attempt", 1, "queued-action"),
                        )

                queued_task = asyncio.create_task(queued_owner())
                await asyncio.wait_for(queued_started.wait(), 2)
                async with asyncio.timeout(2):
                    while lifecycle.binding.arbiter.pending_count != 1:
                        await asyncio.sleep(0.005)

                shutdown_task = application._begin_runtime_shutdown(application.app)
                assert shutdown_task is application._begin_runtime_shutdown(application.app)
                assert await asyncio.wait_for(shutdown_task, 2) == 1
                with pytest.raises(asyncio.CancelledError):
                    await pending_owner
                with pytest.raises((asyncio.CancelledError, ResourceArbitrationUnavailable)):
                    await queued_task
                assert lifecycle.binding.arbiter.pending_count == 0
                assert lease in lifecycle.binding.arbiter.unresolved_leases

            assert application.app.state._native_arbitration is unresolved_lifecycle
            assert close_calls == []
            # The local ownership fence is deliberately retained after an
            # uncertain drain, including after the app lifespan has exited.
            competing = _competing_process(database_path, effects_directory)
            assert competing.returncode == 23, competing.stdout + competing.stderr
    finally:
        shutdown.reset()


@pytest.mark.asyncio
@pytest.mark.parametrize("early_shutdown", [False, True], ids=["startup-error", "shutdown"])
async def test_partial_startup_never_publishes_native_binding(tmp_path, monkeypatch, early_shutdown):
    import app as application
    from src import shutdown
    from src.agent_runtime.native_lifecycle import NativeArbitrationConfig
    from src.agent_runtime.resource_arbitration import ArbitrationLimits

    monkeypatch.setattr(application, "_startup_tasks", [], raising=False)
    monkeypatch.setattr(application, "upload_cleanup_task", None)
    monkeypatch.setattr(application.webhook_manager, "close", _inert_startup)
    monkeypatch.setattr(application.mcp_manager, "disconnect_all", _inert_startup)
    from src.agent_tools import web_tools
    monkeypatch.setattr(web_tools, "shutdown_private_browser_sessions", _inert_startup)

    from src import agent_runs
    monkeypatch.setattr(agent_runs, "stop_all_and_wait", _no_owner_work)
    monkeypatch.setattr(shutdown, "stop_runtime", _bounded_stop_runtime(shutdown.stop_runtime))
    monkeypatch.setattr(shutdown, "close_resource", _close_immediately)
    shutdown.reset()

    try:
        with isolated_session_database(tmp_path) as (_manager, db):
            engine = db.engine
            database_path = Path(engine.url.database)
            effects_directory = database_path.parent / "effects"
            effects_directory.mkdir()
            config = NativeArbitrationConfig(
                effects_directory,
                ArbitrationLimits(max_active=1, max_pending=1,
                                  max_active_per_attempt=1, max_pending_per_attempt=1),
                busy_timeout_ms=100,
            )
            _reset_app_native_state(monkeypatch, application.app, config)

            async def fail_after_native_initialization():
                with engine.connect() as connection:
                    names = {row[0] for row in connection.exec_driver_sql(
                        "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                assert "b2_executions" in names
                if early_shutdown:
                    assert await application._begin_runtime_shutdown() == 0
                    return
                raise RuntimeError("injected startup failure")

            monkeypatch.setattr(application, "_startup_event", fail_after_native_initialization)
            expected = "Shutdown interrupted" if early_shutdown else "injected startup failure"
            with pytest.raises(RuntimeError, match=expected):
                async with application.app.router.lifespan_context(application.app):
                    pytest.fail("failed startup entered the application lifespan")
            assert application.app.state._native_arbitration is None
    finally:
        shutdown.reset()


@pytest.mark.asyncio
async def test_stopped_invocation_loop_is_counted_until_explicitly_resumed(tmp_path, monkeypatch):
    import app as application
    from src import shutdown
    from src.agent_runtime.native_lifecycle import NativeArbitrationConfig
    from src.agent_runtime.resource_arbitration import ArbitrationLimits

    monkeypatch.setattr(application, "_startup_event", _inert_startup)
    monkeypatch.setattr(application, "_startup_tasks", [], raising=False)
    monkeypatch.setattr(application, "upload_cleanup_task", None)
    monkeypatch.setattr(application.webhook_manager, "close", _inert_startup)
    monkeypatch.setattr(application.mcp_manager, "disconnect_all", _inert_startup)
    from src.agent_tools import web_tools
    monkeypatch.setattr(web_tools, "shutdown_private_browser_sessions", _inert_startup)
    from src import agent_runs
    monkeypatch.setattr(agent_runs, "stop_all_and_wait", _no_owner_work)
    monkeypatch.setattr(shutdown, "stop_runtime", _bounded_stop_runtime(shutdown.stop_runtime))
    monkeypatch.setattr(shutdown, "close_resource", _close_immediately)
    shutdown.reset()

    caller_loop = asyncio.new_event_loop()
    caller_ready, caller_stopped, caller_resume, caller_exit = (Event() for _ in range(4))
    thread_error = []

    def run_caller_loop():
        asyncio.set_event_loop(caller_loop)
        caller_ready.set()
        try:
            while not caller_exit.is_set():
                caller_loop.run_forever()
                if not caller_exit.is_set():
                    caller_stopped.set()
                    caller_resume.wait(3)
                    caller_resume.clear()
        except BaseException as error:  # surfaced in the test thread
            thread_error.append(error)
        finally:
            asyncio.set_event_loop(None)

    thread = Thread(target=run_caller_loop, daemon=True)
    thread.start()
    assert caller_ready.wait(2)
    try:
        with isolated_session_database(tmp_path) as (_manager, db):
            engine = db.engine
            database_path = Path(engine.url.database)
            effects_directory = database_path.parent / "effects"
            effects_directory.mkdir()
            config = NativeArbitrationConfig(
                effects_directory,
                ArbitrationLimits(max_active=1, max_pending=1,
                                  max_active_per_attempt=1, max_pending_per_attempt=1),
                busy_timeout_ms=100,
            )
            _reset_app_native_state(monkeypatch, application.app, config)

            async with application.app.router.lifespan_context(application.app):
                lifecycle = application.app.state._native_arbitration
                registered, finished = Event(), Event()

                async def owner_scope():
                    with lifecycle.invocation():
                        registered.set()
                        try:
                            await asyncio.Event().wait()
                        finally:
                            finished.set()

                future = asyncio.run_coroutine_threadsafe(owner_scope(), caller_loop)
                assert await asyncio.to_thread(registered.wait, 2)
                caller_loop.call_soon_threadsafe(caller_loop.stop)
                assert await asyncio.to_thread(caller_stopped.wait, 2)

                # Shutdown cannot deliver cancellation while this caller loop
                # is stopped, so the registered scope remains unresolved.
                shutdown_task = application._begin_runtime_shutdown(application.app)
                assert await asyncio.wait_for(shutdown_task, 2) == 1
                assert application.app.state._native_arbitration is lifecycle
                assert not finished.is_set()

                # Resume the stopped caller only to let cancellation unwind its
                # invocation context during test teardown.
                caller_resume.set()
                assert await asyncio.to_thread(finished.wait, 2)
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wrap_future(future)
            assert application.app.state._native_arbitration is lifecycle
    finally:
        caller_exit.set()
        caller_resume.set()
        if caller_loop.is_running():
            caller_loop.call_soon_threadsafe(caller_loop.stop)
        thread.join(3)
        if not caller_loop.is_closed():
            caller_loop.close()
        shutdown.reset()
    assert not thread.is_alive()
    assert thread_error == []


async def _inert_startup():
    return None


async def _no_owner_work(*_args, **_kwargs):
    return 0


class _NoOwnerWork:
    async def stop(self, **_kwargs):
        return 0

    async def shutdown(self, **_kwargs):
        return 0


async def _close_immediately(awaitable, **_kwargs):
    await awaitable
    return True


def _bounded_stop_runtime(real_stop_runtime):
    async def stop_runtime(*, drain_native=None, **_kwargs):
        return await real_stop_runtime(
            scheduler=_NoOwnerWork(), research_handler=_NoOwnerWork(),
            startup_tasks=(), drain_native=drain_native, timeout=0.1,
        )
    return stop_runtime


def _reset_app_native_state(monkeypatch, application, config):
    state = application.state
    monkeypatch.setattr(state, "_native_arbitration_config", config, raising=False)
    monkeypatch.setattr(state, "_native_arbitration_started", False, raising=False)
    monkeypatch.setattr(state, "_native_arbitration", None, raising=False)
    monkeypatch.setattr(state, "_runtime_shutdown_task", None, raising=False)
    monkeypatch.setattr(state, "_application_shutdown_task", None, raising=False)
