"""Offline probe for ownership of the nested chat stream wrapper.

Run with ``python -m tests.manual_agent_runs_forwarding_probe``. The route
function is extracted from its AST so this probe imports no application route.
"""

import ast
import asyncio
import contextlib
from contextlib import aclosing
import gc
import json
from pathlib import Path
import weakref

from src import agent_runs


PARTIAL = "data: forwarding-probe\n\n"


def extract_safe_stream():
    route_path = Path(__file__).resolve().parents[1] / "routes" / "chat_routes.py"
    tree = ast.parse(route_path.read_text(encoding="utf-8"), filename=str(route_path))
    matches = [node for node in ast.walk(tree)
               if isinstance(node, ast.AsyncFunctionDef) and node.name == "_safe_stream"]
    if len(matches) != 1:
        raise RuntimeError(f"expected one _safe_stream definition, found {len(matches)}")
    source = "from typing import AsyncGenerator\n\n" + ast.unparse(matches[0])
    namespace = {}
    exec(compile(source, str(route_path), "exec"), namespace)
    return namespace["_safe_stream"]


class Shutdown:
    @staticmethod
    def is_shutting_down():
        return False


async def collect(session, run):
    return [item async for item in agent_runs.subscribe(session, run)]


async def run_case(name, safe_stream, owned_control):
    previous_runs = agent_runs._RUNS
    previous_grace = agent_runs._EVICT_GRACE_S
    previous_publish = agent_runs._publish
    previous_logger_disabled = agent_runs.logger.disabled
    agent_runs.logger.disabled = True
    agent_runs._RUNS = {}
    agent_runs._EVICT_GRACE_S = 0
    session = f"forwarding-{name}"
    lifecycle = []
    save_started = asyncio.Event()
    release_save = asyncio.Event()
    save_done = asyncio.Event()
    inner_refs = []
    finalizer_tasks = set()
    background_tasks = set()
    outer = None
    run = None
    faulted = {"value": False}
    original_publish = agent_runs._publish

    # The route calls stream_with_save as an async-generator factory.
    def make_inner():
        async def inner():
            try:
                yield PARTIAL
            finally:
                lifecycle.append("inner-save-started")
                save_started.set()
                await release_save.wait()
                lifecycle.append("inner-saved")
                save_done.set()
        stream = inner()
        inner_refs.append(weakref.ref(stream))
        return stream

    def fault_once(run_ref, item):
        if not faulted["value"] and item == PARTIAL:
            faulted["value"] = True
            raise RuntimeError("injected detached-run publish fault")
        original_publish(run_ref, item)

    async def execute():
        nonlocal outer, run
        existing_tasks = set(asyncio.all_tasks())
        namespace = {
            "AsyncGenerator": __import__("typing").AsyncGenerator,
            "_shutdown": Shutdown(),
            "_active_streams": {session: object()},
            "session": session,
            "stream_with_save": make_inner,
            "aclosing": aclosing,
            "contextlib": contextlib,
        }
        safe_stream.__globals__.update(namespace)
        extracted = safe_stream
        if owned_control:
            async def extracted():
                try:
                    async with aclosing(make_inner()) as inner_stream:
                        async for chunk in inner_stream:
                            if namespace["_shutdown"].is_shutting_down():
                                break
                            yield chunk
                finally:
                    namespace["_active_streams"].pop(session, None)

        outer = extracted()
        agent_runs._publish = fault_once
        run = agent_runs.start(session, outer)

        async def observe_terminal():
            observed = await collect(session, run)
            return {
                "events": observed,
                "inner_save_started": save_started.is_set(),
                "inner_saved": save_done.is_set(),
                "lifecycle": list(lifecycle),
                "status": run.status,
            }

        observer = asyncio.create_task(observe_terminal())
        background_tasks.add(observer)
        await save_started.wait()
        blocked_before_release = not run.task.done()
        if blocked_before_release:
            # A correctly owning wrapper waits here. Release the same gate in
            # both cases before requiring its successful terminal observation.
            assert not observer.done()
            at_terminal = None
        else:
            at_terminal = await observer
        current = asyncio.current_task()
        background_tasks.update(task for task in asyncio.all_tasks()
                                if task not in existing_tasks and task is not current and not task.done())
        finalizer_tasks.update(task for task in background_tasks
                               if type(task.get_coro()).__name__ == "async_generator_athrow")
        release_save.set()
        await run.task
        if at_terminal is None:
            at_terminal = await observer
        contract_met = at_terminal["inner_saved"]
        await save_done.wait()
        if outer is not None:
            await outer.aclose()
        if finalizer_tasks:
            await asyncio.gather(*finalizer_tasks)
        other_background = background_tasks - finalizer_tasks
        if other_background:
            await asyncio.gather(*other_background, return_exceptions=True)
        if run.evict_task is not None:
            if not run.evict_task.done():
                await run.evict_task
        gc.collect()
        after_cleanup = {
            "lifecycle": list(lifecycle),
            "inner_saved": save_done.is_set(),
            "inner_references_alive": sum(ref() is not None for ref in inner_refs),
            "finalizer_tasks_observed": len(finalizer_tasks),
            "finalizer_tasks_done": sum(task.done() for task in finalizer_tasks),
            "other_background_tasks_done": sum(task.done() for task in other_background),
            "run_task_done": run.task.done(),
            "outer_closed": outer.ag_frame is None,
            "subscriber_count": len(run.subscribers),
            "registry_runs": len(agent_runs._RUNS),
        }
        return {"case": name, "at_terminal_observation": at_terminal,
                "blocked_before_save_release": blocked_before_release,
                "after_explicit_cleanup": after_cleanup, "contract_met": contract_met}

    try:
        async with asyncio.timeout(5):
            return await execute()
    finally:
        release_save.set()
        agent_runs._publish = previous_publish
        if outer is not None:
            await outer.aclose()
        owned = [task for task in (run.task, run.evict_task) if task is not None] if run is not None else []
        for task in owned:
            if not task.done():
                task.cancel()
        if owned:
            await asyncio.gather(*owned, return_exceptions=True)
        if finalizer_tasks:
            await asyncio.gather(*finalizer_tasks, return_exceptions=True)
        if background_tasks - finalizer_tasks:
            await asyncio.gather(*(background_tasks - finalizer_tasks), return_exceptions=True)
        agent_runs._RUNS.clear()
        agent_runs._RUNS = previous_runs
        agent_runs._EVICT_GRACE_S = previous_grace
        agent_runs.logger.disabled = previous_logger_disabled


async def main():
    safe_stream = extract_safe_stream()
    actual = await run_case("route_safe_stream", safe_stream, False)
    control = await run_case("owned_aclosing_control", safe_stream, True)
    return {
        "source": "routes/chat_routes.py AST _safe_stream",
        "contract_met": actual["contract_met"],
        "control_contract_met": control["contract_met"],
        "cases": [actual, control],
    }


if __name__ == "__main__":
    print(json.dumps(asyncio.run(main()), sort_keys=True))
