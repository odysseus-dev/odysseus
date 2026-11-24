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


def test_start_poller_inside_the_running_loop_starts_one_poller(monkeypatch):
    monkeypatch.setattr(email_pollers, "_poller_task", None)
    monkeypatch.setenv("ODYSSEUS_INPROCESS_POLLERS", "1")
    started = []

    async def fake_poller():
        started.append(True)
        await asyncio.sleep(3600)

    monkeypatch.setattr(email_pollers, "_scheduled_email_poller", fake_poller)

    async def boot():
        email_pollers._start_poller()
        email_pollers._start_poller()  # a second caller must not add another
        await asyncio.sleep(0)
        task = email_pollers._poller_task
        task.cancel()
        return task

    task = asyncio.run(boot())
    assert started == [True]
    assert task.cancelled() or task.done()


def test_start_poller_respects_the_external_driver_setting(monkeypatch):
    monkeypatch.setattr(email_pollers, "_poller_task", None)
    monkeypatch.setenv("ODYSSEUS_INPROCESS_POLLERS", "0")

    async def boot():
        email_pollers._start_poller()

    asyncio.run(boot())
    assert email_pollers._poller_task is None
