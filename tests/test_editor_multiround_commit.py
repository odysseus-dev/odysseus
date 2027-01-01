"""An editor grant advances only across an exact native commit shown in a new round."""
from types import SimpleNamespace

import pytest
from core import database
from src import llm_core
from src.agent_runtime.authority import OperationGrant, RequestAuthority
from src.agent_runtime.effect_log import EffectLog
from src.agent_runtime.journal import current_journal
from tests.approval_security_helpers import security_admin, signed_chat_session
from tests.helpers.database import disposable_database
from tests.test_canonical_execution_candidate import call, frames, request, run


@pytest.mark.parametrize('concurrent_save', [False, True])
async def test_two_editor_rounds_follow_only_the_committed_revision(monkeypatch, tmp_path, security_admin, concurrent_save):
    owner, session = 'alice', 'candidate'
    options = request(security_admin, 'main', forced_tools={'edit_document'}, turn_contract=None,
                      active_document=SimpleNamespace(id='selected'),
                      messages=[{'role': 'user', 'content': 'Revise the draft in two passes.'}],
                      history_session=signed_chat_session(owner, session),
                      request_authority=RequestAuthority('two-edits', owner, session, str(security_admin),
                                                         grants=(OperationGrant('edit_document'),)))
    snapshots = []
    logs = []
    with disposable_database(tmp_path) as factory:
        monkeypatch.setattr(database, 'SessionLocal', factory)
        monkeypatch.setattr('src.database.SessionLocal', factory)
        with factory.begin() as db:
            db.add(database.Session(id=session, name='test', owner=owner, endpoint_url=options['endpoint_url'], model=options['model']))
            db.add(database.Document(id='selected', session_id=session, owner=owner, title='Draft', current_content='Draft one', version_count=1))

        async def provider(**kwargs):
            snapshots.append(next(m['content'] for m in kwargs['messages'] if 'Open editor kind:' in str(m.get('content'))))
            logs.append(current_journal().effects)
            if len(snapshots) == 1:
                chunks = frames(call('first-edit', 'edit_document', {'edits': [{'find': 'one', 'replace': 'two'}]}))
            elif len(snapshots) == 2:
                if concurrent_save:
                    with factory.begin() as db:
                        db.get(database.Document, 'selected').current_content = 'Human saved two'
                chunks = frames(call('second-edit', 'edit_document', {'edits': [{'find': 'two', 'replace': 'three'}]}))
            else:
                chunks = frames(answer='Finished.')
            for chunk in chunks:
                yield chunk

        monkeypatch.setattr(llm_core, 'stream_llm', provider)
        _, events = await run(options)
        outputs = [e for e in events if e.get('type') == 'tool_output']
        assert [o['operation_succeeded'] for o in outputs] == [True, not concurrent_save]
        assert 'Draft two' in snapshots[1] and 'Draft one' not in snapshots[1]
        with factory() as db:
            assert db.get(database.Document, 'selected').current_content == ('Human saved two' if concurrent_save else 'Draft three')
            versions = db.query(database.DocumentVersion).order_by(database.DocumentVersion.version_number).all()
            assert [v.content for v in versions] == (['Draft two'] if concurrent_save else ['Draft two', 'Draft three'])
            persisted = EffectLog.load(logs[0].run_id, directory=logs[0].path.parent).history()
            assert [o.evidence_event_id for o in persisted.observations if o.mechanism.value == 'native_document_commit'] == [v.id for v in versions]
