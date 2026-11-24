"""The scheduled-email poller starts with the app, not with the first inbox view.

`_start_poller()` runs at import time with no event loop and only registers a
deferred start, which the inbox list route used to be the only caller of. A
restart with nobody opening the inbox left "send later" mail and queued task
output unsent.
"""
import ast
import asyncio
from pathlib import Path

import routes.email_pollers as email_pollers


def _function(tree, name):
    return next(node for node in ast.walk(tree)
                if isinstance(node, ast.AsyncFunctionDef) and node.name == name)


def test_app_startup_starts_the_scheduled_email_poller():
    tree = ast.parse((Path(__file__).parents[1] / "app.py").read_text(encoding="utf-8"))
    startup = _function(tree, "_startup_event")
    calls = {node.func.id for node in ast.walk(startup)
             if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)}
    assert "_start_poller" in calls
    # Shutdown cancels only the tasks in _startup_tasks, so the poller task
    # that startup gets back must be appended there.
    poller_names = {
        target.id for node in ast.walk(startup)
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Name) and node.value.func.id == "_start_poller"
        for target in node.targets if isinstance(target, ast.Name)
    }
    registered = {
        arg.id for node in ast.walk(startup)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        and node.func.attr == "append" and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "_startup_tasks"
        for arg in node.args if isinstance(arg, ast.Name)
    }
    assert poller_names & registered


def test_start_poller_inside_the_running_loop_starts_one_poller(monkeypatch):
    monkeypatch.setattr(email_pollers, "_poller_task", None)
    monkeypatch.setenv("ODYSSEUS_INPROCESS_POLLERS", "1")
    started = []

    async def fake_poller():
        started.append(True)
        await asyncio.sleep(3600)

    monkeypatch.setattr(email_pollers, "_scheduled_email_poller", fake_poller)

    async def boot():
        first = email_pollers._start_poller()
        second = email_pollers._start_poller()  # a second caller must not add another
        await asyncio.sleep(0)
        task = email_pollers._poller_task
        task.cancel()
        return first, second, task

    first, second, task = asyncio.run(boot())
    assert started == [True]
    # Both callers get the one running task back, for shutdown to cancel.
    assert first is task and second is task
    assert task.cancelled() or task.done()


def test_start_poller_hands_back_only_a_task_this_loop_can_stop(monkeypatch):
    # The poller starts once per process. Startup adds the returned task to
    # the tasks that shutdown cancels and awaits, so a task that another loop
    # runs, or that shutdown already cancelled, must not come back.
    monkeypatch.setenv("ODYSSEUS_INPROCESS_POLLERS", "1")

    async def fake_poller():
        await asyncio.sleep(3600)

    monkeypatch.setattr(email_pollers, "_scheduled_email_poller", fake_poller)

    async def boot():
        return email_pollers._start_poller()

    other_loop = asyncio.new_event_loop()
    try:
        elsewhere = other_loop.create_task(fake_poller())
        monkeypatch.setattr(email_pollers, "_poller_task", elsewhere)
        assert asyncio.run(boot()) is None
        assert email_pollers._poller_task is elsewhere
    finally:
        elsewhere.cancel()
        other_loop.run_until_complete(asyncio.sleep(0))
        other_loop.close()

    async def boot_stop_boot():
        first = email_pollers._start_poller()
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        return first, email_pollers._start_poller()

    monkeypatch.setattr(email_pollers, "_poller_task", None)
    first, again = asyncio.run(boot_stop_boot())
    assert first.cancelled()
    assert again is None


def test_start_poller_respects_the_external_driver_setting(monkeypatch):
    monkeypatch.setattr(email_pollers, "_poller_task", None)
    monkeypatch.setenv("ODYSSEUS_INPROCESS_POLLERS", "0")

    async def boot():
        return email_pollers._start_poller()

    assert asyncio.run(boot()) is None
    assert email_pollers._poller_task is None
