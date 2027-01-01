"""Finish keeps the committed editor revision and joins its provider."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from core import database
from src import agent_runs, llm_core
from src.agent_runtime.authority import OperationGrant, RequestAuthority
from src.agent_runtime.canonical_adapter import stream_application_turn
from tests.approval_security_helpers import security_admin, signed_chat_session  # noqa: F401
from tests.helpers.database import disposable_database
from tests.test_canonical_execution_candidate import call, frames, request


@pytest.mark.parametrize(('finish_before_commit', 'max_rounds'), [(True, 3), (True, 1), (False, 3)])
async def test_finish_preserves_the_saved_revision(
    monkeypatch, tmp_path, security_admin, finish_before_commit, max_rounds,
):
    session, owner = 'candidate', 'alice'
    options = request(
        security_admin, 'main', max_tokens=256, max_tool_calls=3, context_length=0,
        forced_tools={'edit_document'}, turn_contract=None,
        active_document=SimpleNamespace(id='selected'),
        history_session=signed_chat_session(owner, session),
        messages=[{'role': 'user', 'content': 'Fix the spelling in the open document.'}],
        request_authority=RequestAuthority(
            'editor-finish', owner, session, str(security_admin),
            grants=(OperationGrant('edit_document'),),
        ),
    )
    options['max_rounds'] = max_rounds
    options['client_runtime_context']['unattended_mode'] = False
    ready, release, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    entered = []

    async def provider(**kwargs):
        entered.append(kwargs['session_id'])
        if len(entered) == 1:
            if finish_before_commit:
                ready.set()
                await release.wait()
            for chunk in frames(call('edit', 'edit_document', {
                'edits': [{'find': 'A sentnce.', 'replace': 'A sentence.'}],
            })):
                yield chunk
            return
        assert len(entered) == 2 and not finish_before_commit
        try:
            ready.set()
            await release.wait()
        finally:
            closed.set()

    monkeypatch.setattr(llm_core, 'stream_llm', provider)
    with disposable_database(tmp_path) as factory:
        monkeypatch.setattr(database, 'SessionLocal', factory)
        monkeypatch.setattr('src.database.SessionLocal', factory)
        with factory.begin() as db:
            db.add(database.Session(
                id=session, name='test', owner=owner, endpoint_url=options['endpoint_url'],
                model=options['model'],
            ))
            db.add(database.Document(
                id='selected', session_id=session, owner=owner, title='Draft',
                current_content='A sentnce.', version_count=1,
            ))
        run = agent_runs.start(session, stream_application_turn(**options), owner=owner)
        try:
            async with asyncio.timeout(3):
                await ready.wait()
                assert not agent_runs.request_finish(session, 'unrelated-run')
                assert agent_runs.request_finish(session, run.run_id)
                if finish_before_commit:
                    release.set()
                chunks = [chunk async for chunk in agent_runs.subscribe(session, run)]
            assert run.task.done()
            if not finish_before_commit:
                assert closed.is_set()
            assert len(entered) == (1 if finish_before_commit else 2)
            events = [json.loads(chunk[6:]) for chunk in chunks if chunk.startswith('data: {')]
            writes = [event for event in events if event.get('type') == 'doc_update']
            assert len(writes) == 1 and writes[0]['content'] == 'A sentence.'
            assert any('so far are saved' in event.get('content', '').lower()
                       for event in events if event.get('type') == 'final_response')
            assert chunks[-1] == 'data: [DONE]\n\n'
            with factory() as db:
                document = db.get(database.Document, 'selected')
                assert (document.current_content, document.version_count) == ('A sentence.', 2)
        finally:
            if not run.task.done():
                run.task.cancel()
            await asyncio.gather(run.task, return_exceptions=True)
            if run.evict_task is not None:
                run.evict_task.cancel()
                await asyncio.gather(run.evict_task, return_exceptions=True)
            agent_runs._RUNS.pop(session, None)
