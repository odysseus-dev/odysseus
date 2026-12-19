"""Client streams omit private exceptions from the native tool path."""

import asyncio
import json
from contextlib import aclosing
from uuid import uuid4

import pytest
from starlette.responses import StreamingResponse

from src import agent_runs
from src.agent_runtime.canonical_adapter import stream_application_turn
from src.agent_tools import TOOL_HANDLERS
from tests.approval_security_helpers import security_admin
from tests.test_canonical_execution_candidate import call, frames, request, script


async def _client_chunks(generator, detached):
    session = 'redaction-' + uuid4().hex
    run = None
    try:
        if detached:
            run = agent_runs.start(session, generator)
            await run.task
            generator = agent_runs.subscribe(session, run)
        response = StreamingResponse(generator, media_type='text/event-stream')
        async with aclosing(response.body_iterator) as stream:
            return [chunk async for chunk in stream]
    finally:
        if run is not None:
            if run.evict_task:
                run.evict_task.cancel()
                await asyncio.gather(run.evict_task, return_exceptions=True)
            agent_runs._RUNS.pop(session, None)


@pytest.mark.parametrize('detached', [False, True])
async def test_native_tool_exception_stays_out_of_client_stream(monkeypatch, security_admin, detached):
    diagnostic = 'fixture private native backend diagnostic'
    source = security_admin / 'fixture.txt'
    source.write_text('fixture')
    requests = script(monkeypatch, [
        frames(call('read-1', 'read_file', {'path': str(source)})),
        frames(answer='The file could not be read.'),
    ])

    async def backend(*args, **kwargs):
        raise RuntimeError(diagnostic)

    monkeypatch.setitem(TOOL_HANDLERS, 'read_file', backend)
    options = request(security_admin, 'main', max_tokens=256, max_tool_calls=3, context_length=0)
    chunks = await _client_chunks(stream_application_turn(**options), detached)
    events = [json.loads(chunk[6:]) for chunk in chunks
              if chunk.startswith('data: {')]
    failed, = [e for e in events if e.get('type') == 'tool_output']
    assert failed['operation_succeeded'] is False
    assert failed['exit_code'] == 1
    assert diagnostic not in ''.join(chunks)
    assert diagnostic not in json.dumps([item[0]['messages'] for item in requests])
