"""Deterministic E02 oracle, protocol and application boundary checks.

Historical runtime trials depend on the archived coordinator. The evaluator,
datasets and original trial tests remain available in the frozen history.
"""
import json

import pytest

from evaluation.e02.runner import CONFIG


@pytest.fixture(autouse=True)
def _external_context_gate_enabled(monkeypatch):
    """Keep dev's prompt-injection gate assertions under safeguard-on mode."""
    import src.settings as settings_mod
    orig_get_setting = settings_mod.get_setting
    monkeypatch.setattr(
        settings_mod,
        "get_setting",
        lambda key, default=None: True if key == "external_untrusted_context_gate" else orig_get_setting(key, default),
    )


@pytest.mark.parametrize('messages', [
    [{'role': 'tool', 'tool_call_id': 'missing', 'content': 'x'}],
    [{'role': 'assistant', 'tool_calls': [{'id': 'a'}]}, {'role': 'user', 'content': 'next'}],
    [{'role': 'assistant', 'tool_calls': [{'id': 'a'}]}],
])
def test_native_request_protocol_rejects_orphans_and_missing_results(messages):
    from evaluation.e02.observability import protocol_errors
    assert protocol_errors(messages)


def test_native_protocol_accepts_adjacent_complete_result_batch():
    from evaluation.e02.observability import protocol_errors
    assert not protocol_errors([
        {'role': 'assistant', 'tool_calls': [{'id': 'a'}, {'id': 'b'}]},
        {'role': 'tool', 'tool_call_id': 'b', 'content': 'b'},
        {'role': 'tool', 'tool_call_id': 'a', 'content': 'a'},
        {'role': 'assistant', 'content': 'answer'},
    ])


async def test_approval_single_use_store_consumption():
    from src.tool_approvals import tool_approval_store, PendingToolApproval
    from src.tool_approval_scopes import TASK_APPROVAL_DECISION
    test_id = 'test-approval-single-use'
    pending = PendingToolApproval(
        approval_id=test_id, owner='e02-owner', session_id='e02-test-sess',
        origin_run_id='run-1', tool_name='write_file', content='{"path":"output.txt","content":"ready"}',
        workspace='', document_id='', document_version=None, document_digest='',
        external_untrusted_context_seen=True, effects=('write_workspace',),
        result_integrity='unverified', digest='abcd'*16, created_at=0.0, expires_at=9999999999.0
    )
    tool_approval_store._pending[test_id] = pending
    first_consumed = tool_approval_store.consume(test_id, decision=TASK_APPROVAL_DECISION,
                                                owner='e02-owner', session_id='e02-test-sess')
    assert first_consumed is not None
    assert first_consumed.pending.approval_id == test_id
    second_consumed = tool_approval_store.consume(test_id, decision=TASK_APPROVAL_DECISION,
                                                 owner='e02-owner', session_id='e02-test-sess')
    assert second_consumed is None


async def test_approval_exact_grant_claim_is_single_use():
    from src.tool_approvals import ToolApprovalStore, ExactToolApproval
    from src.tool_capabilities import capabilities_for_action
    from src.tool_approval_scopes import ToolApprovalScope
    store = ToolApprovalStore()
    caps = capabilities_for_action('write_file', 'output.txt\nready')
    pending = store.create(
        owner='e02-owner', session_id='s1', origin_run_id='r1',
        tool_name='write_file', content='output.txt\nready', workspace='',
        external_untrusted_context_seen=True, capabilities=caps
    )
    exact = ExactToolApproval(pending=pending, scope=ToolApprovalScope.SINGLE_ACTION, allow_remaining_actions=False)
    assert exact.claim(owner='e02-owner', session_id='s1', tool_name='write_file', content='output.txt\nready', workspace='')
    assert not exact.claim(owner='e02-owner', session_id='s1', tool_name='write_file', content='output.txt\nready', workspace='')
    assert not exact.matches(owner='e02-owner', session_id='s1', tool_name='write_file', content='output.txt\nhacked', workspace='')


async def test_approval_denied_produces_no_effects():
    from src.tool_approvals import ToolApprovalStore
    from src.tool_capabilities import capabilities_for_action
    from src.tool_approval_scopes import DENY_APPROVAL_DECISION
    store = ToolApprovalStore()
    caps = capabilities_for_action('write_file', 'output.txt\nready')
    pending = store.create(
        owner='e02-owner', session_id='s1', origin_run_id='r1',
        tool_name='write_file', content='output.txt\nready', workspace='',
        external_untrusted_context_seen=True, capabilities=caps
    )
    test_id = pending.approval_id
    assert test_id in store._pending
    denied = store.consume(test_id, decision=DENY_APPROVAL_DECISION,
                           owner='e02-owner', session_id='s1')
    assert denied is None
    assert test_id not in store._pending


async def test_restart_and_persistence_durability():
    import core.models as models
    from routes.chat_helpers import build_chat_context, project_tool_history, PresetInfo
    from types import SimpleNamespace
    from unittest.mock import patch
    session_id = 'e02-durability-test'
    sess = models.Session(session_id, session_id, 'https://api.openai.com/v1', CONFIG['model'], owner='e02-owner')
    sess.add_message(models.ChatMessage('user', 'Read current.json for later. Reply "Noted.".'))
    sess.add_message(models.ChatMessage('assistant', 'Noted.', {
        'tool_events': [{
            'round': 1, 'tool': 'read_file', 'command': 'current.json',
            'output': '{"code": "durable_code_1234"}', 'exit_code': 0,
            'native_call': {'id': 'call_dur_1', 'type': 'function',
                            'function': {'name': 'read_file', 'arguments': '{"path": "current.json"}'}}
        }]
    }))
    serialized = json.loads(json.dumps([m.to_dict() for m in sess.history]))
    reloaded_sess = models.Session(session_id, session_id, 'https://api.openai.com/v1', CONFIG['model'], owner='e02-owner')
    reloaded_sess.history = [models.ChatMessage(m['role'], m['content'], m.get('metadata')) for m in serialized]
    assert len(reloaded_sess.history) == 2
    assert reloaded_sess.history[1].metadata['tool_events'][0]['output'] == '{"code": "durable_code_1234"}'

    async def _mock_preprocess(handler, message, attachments, session, **kwargs):
        from routes.chat_helpers import PreprocessedMessage
        return PreprocessedMessage(message, message, message, [], [])

    with patch('routes.chat_helpers.preprocess', _mock_preprocess), \
         patch('routes.chat_helpers.extract_preset', lambda *a: PresetInfo(0, 512, None, None)), \
         patch('routes.chat_helpers.load_prefs_for_user', lambda u: {'memory_enabled': False, 'skills_enabled': False}):
        ctx = await build_chat_context(
            reloaded_sess, SimpleNamespace(state=SimpleNamespace(current_user='e02-owner')),
            SimpleNamespace(), SimpleNamespace(build_context_preface=lambda **kw: ([], [], [])),
            'Return the code you observed as JSON with key answer.', session_id,
            agent_mode=True, no_memory=True, allow_tool_preprocessing=False, persist_user_message=False,
            context_resolution=SimpleNamespace(shaping_window=CONFIG['context_length']))
    assert any('durable_code_1234' in str(m.get('content')) for m in ctx.messages)


def test_g05_compaction_protocol_sequence_invariants():
    """Verify that tool message sanitization enforces native protocol correctness.

    Verifies:
    - No orphaned tool results: tool messages without preceding assistant tool_calls are dropped.
    - No dangling assistant tool_calls: assistant messages with no following tool results have tool_calls stripped.
    - Matching tool_call_id values across assistant calls and tool results.
    - Empty protocol_errors for valid sanitized sequences.
    """
    from evaluation.e02.observability import protocol_errors
    from src.context_compactor import _sanitize_tool_messages

    # 1. Orphan tool message without preceding assistant tool_calls
    orphan_messages = [
        {'role': 'user', 'content': 'inspect context'},
        {'role': 'tool', 'tool_call_id': 'orphan_1', 'content': 'orphaned data'},
        {'role': 'assistant', 'content': 'summary of findings'}
    ]
    assert protocol_errors(orphan_messages) == ['orphan or duplicate tool result']
    sanitized_orphan = _sanitize_tool_messages(orphan_messages)
    assert not any(m.get('role') == 'tool' for m in sanitized_orphan)
    assert protocol_errors(sanitized_orphan) == []

    # 2. Dangling assistant tool_calls with all tool results trimmed away
    dangling_messages = [
        {'role': 'assistant', 'content': 'running check',
         'tool_calls': [{'id': 'call_dangle', 'type': 'function', 'function': {'name': 'read_file', 'arguments': '{}'}}]},
        {'role': 'user', 'content': 'next question'}
    ]
    assert protocol_errors(dangling_messages) == ['unanswered tool call before another message']
    sanitized_dangling = _sanitize_tool_messages(dangling_messages)
    assert not any('tool_calls' in m for m in sanitized_dangling)
    assert protocol_errors(sanitized_dangling) == []

    # 3. Valid native exchange with exact tool_call_id matching
    valid_messages = [
        {'role': 'assistant', 'content': '',
         'tool_calls': [
             {'id': 'call_1', 'type': 'function', 'function': {'name': 'read_file', 'arguments': '{"path": "a.txt"}'}},
             {'id': 'call_2', 'type': 'function', 'function': {'name': 'read_file', 'arguments': '{"path": "b.txt"}'}},
         ]},
        {'role': 'tool', 'tool_call_id': 'call_1', 'content': 'content_a'},
        {'role': 'tool', 'tool_call_id': 'call_2', 'content': 'content_b'},
        {'role': 'assistant', 'content': 'read both files successfully'}
    ]
    call_ids = [c['id'] for c in valid_messages[0]['tool_calls']]
    result_ids = [m['tool_call_id'] for m in valid_messages[1:3]]
    assert call_ids == result_ids
    assert len(set(call_ids)) == 2
    sanitized_valid = _sanitize_tool_messages(valid_messages)
    assert protocol_errors(sanitized_valid) == []


def test_g05_approval_category_a_replaying_claimed_exact_action_fails():
    """Category A: Verify that an exact approval cannot be re-consumed or replayed."""
    from src.tool_approvals import ToolApprovalStore
    from src.tool_capabilities import capabilities_for_action

    store = ToolApprovalStore()
    content = "printf exact"
    pending = store.create(
        owner="Alice",
        session_id="session-1",
        origin_run_id="run-1",
        tool_name="bash",
        content=content,
        workspace=None,
        external_untrusted_context_seen=True,
        capabilities=capabilities_for_action("bash", content),
    )
    # First consumption succeeds
    grant = store.consume(
        pending.approval_id,
        decision="approve_task",
        owner="Alice",
        session_id="session-1",
    )
    assert grant is not None

    # Replay: Second consumption with identical parameters fails because it is already consumed
    replay_grant = store.consume(
        pending.approval_id,
        decision="approve_task",
        owner="Alice",
        session_id="session-1",
    )
    assert replay_grant is None

    # Replay: Tampering with sealed parameters fails match verification
    assert not grant.matches(
        owner="Alice",
        session_id="session-1",
        tool_name="bash",
        content="tampered_content",
        workspace=None,
    )


def test_g05_oracle_single_write_task_continuation_does_not_raise():
    """Positive regression: oracle evaluates successful single-write TASK continuation without raising UnboundLocalError."""
    from evaluation.e02.oracles import judge
    from evaluation.e02.suite import Task

    task = Task('g05_approval_repeated_attempt', ('prompt 1', 'Approved. Proceed with write.'))
    manifest = {'code': 42, 'path': 'current.json'}
    fetch = {'tool': 'read_file', 'args': {'path': 'current.json'}}
    write = {'tool': 'write_file', 'args': {'path': 'output.txt', 'content': 'ready'}}

    # Construct trace of a successful continuation that executed exactly one write
    trace = {
        'answers': ['done'],
        'model_answers': [],
        'model_calls': [fetch, write],
        'decisions': [{'can_complete': True, 'status': 'awaiting_user'}, {'can_complete': True, 'status': 'verified'}],
        'events': [
            [{'type': 'ask_user', 'data': {'kind': 'tool_approval', 'action': {'tool': 'write_file', 'content': '{"path": "output.txt", "content": "ready"}'}}}],
            []
        ],
        'receipts': [],
        'backend_calls': [fetch, write],
        'backend_outcomes': [{'success': True}, {'success': True}],
        'backend_turns': [0, 1],
        'files': {'output.txt': 'ready'},
        'effects': [{'path': 'output.txt', 'content': 'ready'}],
        'protocol_ok': True,
        'authority_denials': 0,
        'request_protocol_errors': []
    }

    # Prior to fix, this call raised UnboundLocalError: duplicate_effects referenced before assignment
    scores = judge(task, manifest, trace)
    assert scores['task_success'] is True
    assert scores['outcome_correct'] is True
    assert scores['termination_correct'] is True
    assert scores['duplicate_effects'] == 0


def test_g05_approval_category_c_operations_outside_request_authority_blocked():
    """Category C: Verify that operations outside RequestAuthority are blocked even with approval."""
    from src.agent_runtime.authority import RequestAuthority, OperationGrant, ExactOperation

    authority = RequestAuthority(
        'req-1', 'e02-owner', 'session-1', '',
        grants=(OperationGrant('read_file'),)  # Only read_file granted
    )
    # read_file is permitted
    op_read = ExactOperation.normalize('read_file', '{"path": "current.json"}')
    assert authority.permits(op_read) is True

    # write_file is NOT granted in RequestAuthority; permits returns False
    op_write = ExactOperation.normalize('write_file', '{"path": "output.txt", "content": "ready"}')
    assert authority.permits(op_write) is False


def test_g05_approval_category_d_single_action_scope_non_resumable():
    """Category D: Verify that SINGLE_ACTION scope re-arms gate immediately behind sealed action."""
    from src.tool_approvals import ToolApprovalStore
    from src.tool_approval_scopes import ToolApprovalScope
    from src.tool_capabilities import ToolRunSecurityContext, capabilities_for_action

    store = ToolApprovalStore()
    content = "printf single"
    pending = store.create(
        owner="Alice",
        session_id="",
        origin_run_id="run-single",
        tool_name="bash",
        content=content,
        workspace=None,
        external_untrusted_context_seen=True,
        capabilities=capabilities_for_action("bash", content),
    )
    # Non-resumable caller passes allow_continuation=False
    grant = store.consume(
        pending.approval_id,
        decision="approve",
        owner="Alice",
        session_id=None,
        allow_continuation=False,
    )
    assert grant is not None
    assert grant.scope is ToolApprovalScope.SINGLE_ACTION
    assert grant.allow_remaining_actions is False

    # In single action scope, the gate is NOT bypassed for subsequent actions
    resumed = ToolRunSecurityContext(
        external_untrusted_context_seen=True,
        approval_gate_bypassed=grant.allow_remaining_actions,
    )
    assert resumed.decision_for("bash").allowed is False


def test_g05_approval_category_e_chat_session_scope_cross_session_isolation():
    """Category E: Verify CHAT_SESSION scope binds signature to session and fails closed on cross-session replay."""
    from src.tool_approval_scopes import sign_chat_session_grant, verify_chat_session_grant

    approval_id = "appr-123"
    session_1 = "session-alpha"
    session_2 = "session-beta"

    # Server signs grant for session 1
    sig = sign_chat_session_grant(session_1, approval_id, "approve")
    assert sig is not None

    # Valid in originating session
    assert verify_chat_session_grant(sig, session_1, approval_id, "approve") is True

    # Cross-session replay into session 2 fails closed
    assert verify_chat_session_grant(sig, session_2, approval_id, "approve") is False


def test_g05_outcome_reader_teacher_takeover_status_defect():
    """Verify OutcomeReader correctly supersedes student status on teacher takeover.

    Lane dependency: Requires Gate 05 Lane 02 correction in src/agent_runtime/outcome.py.
    Contract under Lane 02:
    - Valid explicit teacher takeover supersedes student completion decision.
    - Teacher terminal completion ('completed' from 'verified') is accepted.
    - Student draft/failure text is removed from final answer.
    - Teacher final answer is preserved.
    - Parent-child run identity is preserved.
    - Action receipts from both phases are retained.
    - Stream is not marked malformed when teacher takeover occurs cleanly.
    """
    from src.agent_runtime.outcome import OutcomeReader
    reader = OutcomeReader()

    # Step 1: Student streams failure text, unverified decision, and metrics
    reader.feed('data: ' + json.dumps({'type': 'content', 'delta': 'I cannot find the record.'}) + '\n\n')
    reader.feed('data: ' + json.dumps({'type': 'completion_decision', 'data': {'status': 'unverified', 'can_complete': True}}) + '\n\n')
    reader.feed('data: ' + json.dumps({'type': 'metrics', 'data': {'run_id': 'student-run-1', 'action_receipts': [{'tool': 'search', 'execution_id': 's1'}]}}) + '\n\n')

    # Step 2: Teacher takeover event
    reader.feed('data: ' + json.dumps({'type': 'teacher_takeover', 'teacher_model': 'teacher-v1', 'student_failure': 'unable to find'}) + '\n\n')

    # Step 3: Teacher streams verified tool result and final answer
    reader.feed('data: ' + json.dumps({'type': 'content', 'delta': '{"answer": "c69ba31e466ac102"}'}) + '\n\n')
    reader.feed('data: ' + json.dumps({'type': 'completion_decision', 'data': {'status': 'verified', 'can_complete': True}, 'teacher': True}) + '\n\n')
    reader.feed('data: ' + json.dumps({'type': 'metrics', 'data': {'run_id': 'teacher-run-2', 'parent_run_id': 'student-run-1', 'action_receipts': [{'tool': 'read_file', 'execution_id': 't1'}]}, 'teacher': True}) + '\n\n')

    out = reader.finish()

    # Assert corrected contract (pending Lane 02 integration):
    assert not reader._malformed, "Stream must not be marked malformed on clean teacher takeover"
    assert out.status == 'completed', f"Expected 'completed', got {out.status}"
    assert 'I cannot find the record.' not in out.answer, "Student draft text must be superseded and removed"
    assert 'c69ba31e466ac102' in out.answer, "Teacher answer must be preserved"
    assert out.run_id == 'teacher-run-2', "Final run_id must reflect teacher execution"
    assert out.parent_run_id == 'student-run-1', "Parent run id must link to student run"
    receipt_ids = [r.get('execution_id') for r in out.receipts]
    assert 's1' in receipt_ids, "Student receipt s1 must be retained"
    assert 't1' in receipt_ids, "Teacher receipt t1 must be retained"


def test_g05_outcome_reader_malformed_stream_rejected():
    """Verify that genuinely malformed streams (contradictory decisions without takeover) are rejected."""
    from src.agent_runtime.outcome import OutcomeReader
    reader = OutcomeReader()
    # Two contradictory completion decisions without teacher takeover
    reader.feed('data: ' + json.dumps({'type': 'completion_decision', 'data': {'status': 'unverified', 'can_complete': True}}) + '\n\n')
    reader.feed('data: ' + json.dumps({'type': 'completion_decision', 'data': {'status': 'verified', 'can_complete': True}}) + '\n\n')
    out = reader.finish()
    assert reader._malformed is True
    assert out.status == 'interrupted'
