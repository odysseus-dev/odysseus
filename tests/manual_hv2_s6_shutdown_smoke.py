"""Real app entrypoint and uvicorn signal shutdown with scripted runtime work.

Run under the S6 resource cap. No startup model probes or service connections.
The actual app lifespan, signal wrapper, shutdown hook and run manager execute.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys

from tests.helpers.worker_runtime import isolated_runtime


def main(marker_dir, mode='runtime'):
    markers = Path(marker_dir)
    with isolated_runtime('s6-signal') as root:
        os.environ['DATABASE_URL'] = f'sqlite:///{root / "app.db"}'
        os.environ['APP_PORT'] = '0'
        os.environ['APP_BIND'] = '127.0.0.1'
        os.environ['ODYSSEUS_GRACEFUL_SHUTDOWN_TIMEOUT'] = '20'
        os.environ['ODYSSEUS_TOOL_INDEX_PREWARM'] = '0'
        os.environ['ODYSSEUS_STARTUP_WARMUPS'] = '0'
        os.environ['ODYSSEUS_MODEL_KEEPALIVE'] = '0'
        os.environ['ODYSSEUS_INPROCESS_TASKS'] = '0'
        import uvicorn
        from src import agent_runs
        from src.agent_runtime.tool_task import ToolTask
        original_server = uvicorn.Server

        class ScriptedServer(original_server):
            def __init__(self, config):
                super().__init__(config)
                namespace = config.app.router.lifespan_context.__wrapped__.__globals__
                owned_runs = []
                tool_started = asyncio.Event()
                provider_started = asyncio.Event()

                async def tool(progress):
                    proc = await asyncio.create_subprocess_exec(
                        sys.executable, '-c', 'import time; time.sleep(60)')
                    (markers / 'child.pid').write_text(str(proc.pid))
                    tool_started.set()
                    try:
                        await proc.wait()
                    finally:
                        if proc.returncode is None:
                            proc.kill()
                        await proc.wait()
                        (markers / 'tool-closed').touch()

                async def tool_stream():
                    async with ToolTask(tool) as task:
                        while await task.next_progress() is not None:
                            pass
                        await task.result()
                    yield 'data: [DONE]\n\n'

                async def provider_stream():
                    try:
                        yield 'data: {"delta":"partial"}\n\n'
                        provider_started.set()
                        await asyncio.Event().wait()
                    finally:
                        (markers / 'provider-closed').touch()

                async def producer():
                    try:
                        await tool_started.wait()
                        await provider_started.wait()
                        while not self.started:
                            await asyncio.sleep(0.01)
                        (markers / 'ready').touch()
                        await asyncio.Event().wait()
                    finally:
                        (markers / 'producer-closed').touch()

                async def startup():
                    owned_runs.extend((agent_runs.start('tool', tool_stream()),
                                       agent_runs.start('provider', provider_stream())))
                    config.app.state._startup_tasks = [asyncio.create_task(producer())]

                async def close_transport():
                    assert all(run.task.done() and run.status == 'stopped' for run in owned_runs)
                    assert all('data: [DONE]\n\n' not in run.buffer for run in owned_runs)
                    (markers / 'transports-closed').touch()

                if mode == 'mcp':
                    original_startup = namespace['_startup_event']
                    from src import builtin_mcp

                    async def register(manager):
                        provider_started.set()
                        try:
                            await asyncio.Event().wait()
                        finally:
                            (markers / 'mcp-registration-closed').touch()

                    async def connect():
                        (markers / 'mcp-connected').touch()

                    async def ready():
                        await provider_started.wait()
                        while not self.started:
                            await asyncio.sleep(0.01)
                        (markers / 'ready').touch()

                    async def startup_mcp():
                        await original_startup()
                        config.app.state._startup_tasks.append(asyncio.create_task(ready()))

                    builtin_mcp.register_builtin_servers = register
                    namespace['mcp_manager'].connect_all_enabled = connect
                    namespace['_startup_event'] = startup_mcp
                else:
                    namespace['_startup_event'] = startup
                namespace['mcp_manager'].disconnect_all = close_transport
                namespace['webhook_manager'].close = close_transport
                from src.agent_tools import web_tools
                web_tools.shutdown_private_browser_sessions = close_transport

        uvicorn.Server = ScriptedServer
        try:
            # app.py execs the guarded CLI. Start at that entry in this fixture
            # so the scripted server and transport replacements survive.
            from src.app_cli import main as start_cli

            start_cli()
        finally:
            uvicorn.Server = original_server


if __name__ == '__main__':
    main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else 'runtime')
