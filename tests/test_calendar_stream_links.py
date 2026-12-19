"""Calendar confirmation links through real storage, dispatcher and SSE output."""
import json
import re

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core import database
from src.agent_runtime.authority import OperationGrant, RequestAuthority
from src.tool_policy import ToolPolicy
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
from src.turn_contract import resolve_full_inventory_contract
from tests.test_canonical_execution_candidate import call, frames, run, script


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['create', 'update', 'already_linked', 'failed_update'])
async def test_event_confirmation_stream_preserves_only_successful_links(tmp_path, monkeypatch, case):
    engine = create_engine(f'sqlite:///{tmp_path / "calendar.db"}')
    database.Base.metadata.create_all(engine)
    monkeypatch.setenv('AUTH_ENABLED', 'false')
    monkeypatch.setattr(database, 'SessionLocal', sessionmaker(bind=engine))
    from src.tools.calendar import do_manage_calendar
    args = {'action': 'create_event', 'summary': 'Fixture vet', 'dtstart': '2030-01-01T09:00:00'}
    answer = 'Done. Your vet appointment is scheduled.'
    if case != 'create':
        seed = await do_manage_calendar(json.dumps(args), owner='fixture-owner')
        assert seed['exit_code'] == 0
        args = {'action': 'update_event', 'uid': seed['uid'], 'summary': 'Fixture vet updated'}
        if case == 'already_linked':
            answer += f' [Vet](#event-{seed["uid"]})'
        if case == 'failed_update':
            args['uid'] = 'missing-event'
            answer = 'I could not find that event.'
    script(monkeypatch, [frames(call('event-1', 'manage_calendar', args)),
                         frames(answer=answer)])
    schema = next(s for s in FUNCTION_TOOL_SCHEMAS if s['function']['name'] == 'manage_calendar')
    policy = ToolPolicy()
    contract = resolve_full_inventory_contract(schemas=[schema], policy=policy)
    try:
        owner, session_id = 'fixture-owner', 'fixture-links'
        authority = RequestAuthority('calendar-fixture', owner, session_id, '',
                                     grants=(OperationGrant('manage_calendar'),))
        raw, events = await run({
            'endpoint_url': 'http://model.test', 'model': 'test', 'headers': {},
            'messages': [{'role': 'user', 'content': 'Add Fixture vet on January 1, 2030 at 9 AM.'
                          if case == 'create' else 'Update my calendar event title to Fixture vet updated.'}],
            'turn_contract': contract, 'session_id': session_id, 'owner': owner,
            'disabled_tools': set(), 'tool_policy': policy, 'request_authority': authority,
        })
        tool = next(event for event in events if event.get('type') == 'tool_output')
        assert tool['operation_succeeded'] is (case != 'failed_update'), tool
        saved = await do_manage_calendar(json.dumps({
            'action': 'list_events', 'start': '2030-01-01', 'end': '2030-01-02',
        }), owner='fixture-owner')
        target = re.search(r'#event-([\w-]+)', saved['response']).group(0)
        streamed = ''.join(e.get('delta', '') for e in events)
        if case == 'failed_update':
            assert '#event-' not in streamed
        else:
            assert streamed.count(f']({target})') == 1
        assert streamed.startswith(answer)
        metrics = next(e['data'] for e in events if e.get('type') == 'metrics')
        assert metrics['round_texts'] == [streamed]
        assert metrics['tool_events'][0].get('uid') == (None if case == 'failed_update' else target.removeprefix('#event-'))
        assert raw[-1] == 'data: [DONE]\n\n'
    finally:
        engine.dispose()
