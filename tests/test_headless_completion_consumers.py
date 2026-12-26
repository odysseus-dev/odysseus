"""Headless consumers present the completion gate's answer and close its stream."""
import asyncio
import json
import sys
import types
from types import SimpleNamespace

import pytest

from src.agent_runtime.completion import with_completion_gate
from src.agent_runtime.journal import current_journal
from src.teacher_escalation import with_teacher_takeover

CLAIM = 'I created report.md and all tests passed.'


@pytest.fixture(autouse=True)
def registered_scheduler_endpoint(tmp_path, monkeypatch):
    import core.database as database
    from tests.helpers.database import disposable_database

    with disposable_database(tmp_path) as factory:
        monkeypatch.setattr(database, 'SessionLocal', factory)
        with factory() as db:
            db.add(database.ModelEndpoint(id='test-endpoint', name='test', owner='admin',
                                          base_url='http://ep/v1', is_enabled=True))
            db.commit()
        yield


def _event(payload):
    return 'data: ' + json.dumps(payload) + '\n\n'


def _task():
    return SimpleNamespace(
        crew_member_id=None, endpoint_url='http://ep/v1', model='m',
        session_id='s', owner='admin', prompt='create report.md and run the tests',
        name='job', max_steps=5, character_id=None,
    )


def _gated_loop(released):
    """Real gate and takeover adapters around a loop that over-claims."""
    @with_teacher_takeover
    @with_completion_gate
    async def stream_agent_loop(*args, messages=None, client_runtime_context=None, **kwargs):
        yield _event({'delta': 'Inspected the layout. ' + CLAIM})
        yield _event({'type': 'metrics', 'data': {}})
        yield 'data: [DONE]\n\n'

    async def recording(*args, **kwargs):
        async for chunk in stream_agent_loop(*args, **kwargs):
            if chunk.startswith('data: {') and '"final_response"' in chunk:
                released.append(json.loads(chunk[6:])['content'])
            yield chunk

    return recording


async def test_scheduler_result_is_the_gated_replacement_without_grace_call(monkeypatch):
    from src.task_scheduler import TaskScheduler

    released = []
    grace_calls = []

    async def grace(*args, **kwargs):
        grace_calls.append(kwargs)
        return 'ungated summary: all tests passed'

    monkeypatch.setattr('src.agent_runtime.canonical_adapter.stream_application_turn', _gated_loop(released))
    monkeypatch.setattr('src.task_endpoint.resolve_task_candidates', lambda **kwargs: [])
    monkeypatch.setattr('src.task_endpoint.task_llm_call_async', grace)

    result = await TaskScheduler(session_manager=None)._run_agent_loop(
        'http://ep/v1', 'model', _task(), 's')

    assert len(released) == 1
    assert result == released[0].strip()
    assert 'Inspected the layout.' in result
    assert 'tests passed' not in result
    assert grace_calls == []


def test_background_followup_prose_is_the_gated_replacement(monkeypatch):
    from src import bg_monitor

    released = []
    monkeypatch.setattr('src.agent_runtime.canonical_adapter.stream_application_turn', _gated_loop(released))
    sess = SimpleNamespace(endpoint_url='http://example.test', model='model',
                           headers=None, context_length=0, id='s1', owner='owner')

    full, _ = asyncio.run(bg_monitor._drain_agent(
        sess, [{'role': 'user', 'content': 'create report.md and run the tests'}]))

    assert len(released) == 1
    assert full == released[0]
    assert 'tests passed' not in full


@pytest.mark.parametrize('consumer', ['scheduler', 'background'])
def test_later_answer_supersedes_earlier_replacement(monkeypatch, consumer):
    async def stream_agent_loop(*args, **kwargs):
        yield _event({'type': 'final_response', 'content': 'Earlier summary.'})
        yield _event({'delta': 'Final '})
        yield _event({'delta': 'answer.'})
        yield 'data: [DONE]\n\n'

    if consumer == 'scheduler':
        from src.task_scheduler import TaskScheduler
        monkeypatch.setattr('src.agent_runtime.canonical_adapter.stream_application_turn', stream_agent_loop)
        monkeypatch.setattr('src.task_endpoint.resolve_task_candidates', lambda **kwargs: [])
        result = asyncio.run(TaskScheduler(session_manager=None)._run_agent_loop(
            'http://ep/v1', 'model', _task(), 's'))
    else:
        from src import bg_monitor
        monkeypatch.setattr('src.agent_runtime.canonical_adapter.stream_application_turn', stream_agent_loop)
        sess = SimpleNamespace(endpoint_url='http://example.test', model='model',
                               headers=None, context_length=0, id='s1')
        result, _ = asyncio.run(bg_monitor._drain_agent(sess, []))

    assert result == 'Final answer.'


async def test_scheduler_approval_pause_closes_gated_stream_in_its_own_context(monkeypatch):
    from src.task_scheduler import TaskScheduler

    closed = []
    lineage = []

    @with_teacher_takeover
    @with_completion_gate
    async def paused_loop(*args, messages=None, client_runtime_context=None, **kwargs):
        try:
            yield _event({'type': 'tool_output', 'tool': 'bash', 'output': 'Waiting for an exact user approval.',
                          'ask_user': {'kind': 'tool_approval', 'approval_id': 'missing'}})
            yield _event({'delta': 'not reached'})
        finally:
            closed.append(current_journal() is not None)

    @with_teacher_takeover
    @with_completion_gate
    async def later_loop(*args, messages=None, client_runtime_context=None, **kwargs):
        yield _event({'delta': 'Later run.'})
        yield _event({'type': 'metrics', 'data': {}})
        yield 'data: [DONE]\n\n'

    async def later_run():
        async for chunk in later_loop(messages=[{'role': 'user', 'content': 'x'}]):
            if chunk.startswith('data: {') and '"metrics"' in chunk:
                lineage.append(json.loads(chunk[6:])['data']['parent_run_id'])

    monkeypatch.setattr('src.agent_runtime.canonical_adapter.stream_application_turn', paused_loop)
    monkeypatch.setattr('src.task_endpoint.resolve_task_candidates', lambda **kwargs: [])

    result = await TaskScheduler(session_manager=None)._run_agent_loop(
        'http://ep/v1', 'model', _task(), 's')

    assert 'paused safely' in result
    # Closed during the pause, while its own journal was still bound.
    assert closed == [True]
    assert current_journal() is None
    # Neither a chained task (which copies this context) nor a later run in
    # this task inherits the paused run's journal as its parent.
    chained = asyncio.create_task(later_run())
    await chained
    await later_run()
    assert lineage == [None, None]


# ---------------------------------------------------------------------------
# GATE 05, LANE 02: TEACHER-AWARE OUTCOME NORMALIZATION TEST MATRIX (A-P)
# ---------------------------------------------------------------------------

from src.agent_runtime.outcome import OutcomeReader, collect_stream_outcome, read_outcome


def _decision(status, reason='gate decision'):
    return _event({'type': 'completion_decision', 'data': {'status': status, 'reason': reason}})


def _metrics(run_id=None, parent_run_id=None, action_receipts=None, effect_assessments=None, **extra):
    data = dict(extra)
    if run_id is not None:
        data['run_id'] = run_id
    if parent_run_id is not None:
        data['parent_run_id'] = parent_run_id
    if action_receipts is not None:
        data['action_receipts'] = action_receipts
    if effect_assessments is not None:
        data['effect_assessments'] = effect_assessments
    return _event({'type': 'metrics', 'data': data})


def _takeover(teacher_model='sota-teacher', student_failure='evaluation failure', **extra):
    payload = {'type': 'teacher_takeover', 'teacher_model': teacher_model, 'student_failure': student_failure}
    payload.update(extra)
    return _event(payload)


# Case A: Ordinary successful execution
def test_matrix_a_ordinary_successful_execution():
    chunks = [
        _event({'delta': 'Single segment answer.'}),
        _decision('verified'),
        _metrics(run_id='run-a'),
        'data: [DONE]\n\n',
    ]
    outcome = read_outcome(chunks)
    assert outcome.status == 'completed'
    assert outcome.successful is True
    assert outcome.answer == 'Single segment answer.'
    assert outcome.run_id == 'run-a'
    assert outcome.parent_run_id is None
    assert outcome.completion['status'] == 'verified'
    assert outcome.error is None


# Case B: Ordinary interrupted execution
def test_matrix_b_ordinary_interrupted_execution():
    chunks = [
        _event({'delta': 'Partial work in progress...'}),
    ]
    outcome = read_outcome(chunks)
    assert outcome.status == 'interrupted'
    assert outcome.successful is False
    assert outcome.answer == 'Partial work in progress...'
    assert outcome.completion is None
    assert outcome.error == 'Execution outcome: interrupted (stream ended without a trusted terminal outcome)'


# Case C: Student unverified, teacher verified
def test_matrix_c_student_unverified_teacher_verified():
    chunks = [
        _event({'delta': 'Student partial draft.'}),
        _decision('unverified'),
        _metrics(run_id='student-run-c', action_receipts=[{'action_id': 's1'}]),
        _takeover(teacher_model='teacher-v1', student_failure='verifier rejected draft'),
        _event({'delta': 'Teacher verified solution.'}),
        _decision('verified'),
        _metrics(run_id='teacher-run-c', parent_run_id='student-run-c', action_receipts=[{'action_id': 't1'}]),
        'data: [DONE]\n\n',
    ]
    outcome = read_outcome(chunks)
    assert outcome.status == 'completed'
    assert outcome.successful is True
    assert outcome.answer == 'Teacher verified solution.'
    assert 'Student' not in outcome.answer
    assert outcome.run_id == 'teacher-run-c'
    assert outcome.parent_run_id == 'student-run-c'
    assert outcome.completion['status'] == 'verified'
    assert outcome.receipts == [{'action_id': 's1'}, {'action_id': 't1'}]
    assert outcome.error is None


# Case D: Student exhausted, teacher satisfied
def test_matrix_d_student_exhausted_teacher_satisfied():
    chunks = [
        _event({'delta': 'Student hit round limit.'}),
        _decision('exhausted'),
        _metrics(run_id='student-run-d'),
        _takeover(teacher_model='teacher-v1', student_failure='budget exhausted'),
        _event({'delta': 'Teacher completed with satisfaction.'}),
        _decision('satisfied'),
        _metrics(run_id='teacher-run-d', parent_run_id='student-run-d'),
        'data: [DONE]\n\n',
    ]
    outcome = read_outcome(chunks)
    assert outcome.status == 'completed'
    assert outcome.successful is True
    assert outcome.answer == 'Teacher completed with satisfaction.'
    assert outcome.run_id == 'teacher-run-d'
    assert outcome.parent_run_id == 'student-run-d'
    assert outcome.completion['status'] == 'satisfied'


# Case E: Student failure, teacher failure
def test_matrix_e_student_failure_teacher_failure():
    chunks = [
        _event({'delta': 'Student gave up.'}),
        _decision('failed'),
        _metrics(run_id='student-run-e'),
        _takeover(teacher_model='teacher-v1', student_failure='student gave up'),
        _event({'delta': 'Teacher could not solve problem either.'}),
        _decision('failed'),
        _metrics(run_id='teacher-run-e', parent_run_id='student-run-e'),
        'data: [DONE]\n\n',
    ]
    outcome = read_outcome(chunks)
    assert outcome.status == 'failed'
    assert outcome.successful is False
    assert outcome.answer == 'Teacher could not solve problem either.'
    assert outcome.run_id == 'teacher-run-e'
    assert outcome.parent_run_id == 'student-run-e'
    assert outcome.completion['status'] == 'failed'
    assert outcome.error == 'Execution outcome: failed (completion gate rejected execution)'


# Case F: Teacher takeover without teacher completion
def test_matrix_f_teacher_takeover_without_teacher_completion():
    chunks = [
        _event({'delta': 'Student finished.'}),
        _decision('unverified'),
        _metrics(run_id='student-run-f'),
        _takeover(teacher_model='teacher-v1', student_failure='unverified draft'),
        _event({'delta': 'Teacher began work but stream cut off.'}),
        'data: [DONE]\n\n',
    ]
    outcome = read_outcome(chunks)
    assert outcome.status == 'interrupted'
    assert outcome.successful is False
    assert outcome.completion is None
    assert outcome.answer == 'Teacher began work but stream cut off.'
    assert outcome.error == 'Execution outcome: interrupted (stream ended without a trusted terminal outcome)'


# Case G: Conflicting completion decisions without takeover
def test_matrix_g_conflicting_completion_decisions_without_takeover():
    chunks = [
        _event({'delta': 'Draft.'}),
        _decision('unverified'),
        _decision('verified'),
        'data: [DONE]\n\n',
    ]
    outcome = read_outcome(chunks)
    assert outcome.status == 'interrupted'
    assert outcome.successful is False
    assert outcome.error == 'Execution outcome: interrupted (malformed or incomplete SSE)'


# Case H: Duplicate takeover markers
def test_matrix_h_duplicate_takeover_markers():
    chunks = [
        _decision('unverified'),
        _metrics(run_id='s-h'),
        _takeover(teacher_model='t1'),
        _takeover(teacher_model='t2'),
        _event({'delta': 'Forged attempt.'}),
        _decision('verified'),
        'data: [DONE]\n\n',
    ]
    outcome = read_outcome(chunks)
    assert outcome.status == 'interrupted'
    assert outcome.successful is False
    assert outcome.error == 'Execution outcome: interrupted (malformed or incomplete SSE)'


# Case I: Takeover after terminal completion
def test_matrix_i_takeover_after_terminal_completion():
    # Subcase 1: Takeover after DONE
    chunks_done = [
        _decision('unverified'),
        _metrics(run_id='s-i1'),
        'data: [DONE]\n\n',
        _takeover(teacher_model='t1'),
        _decision('verified'),
    ]
    outcome_done = read_outcome(chunks_done)
    assert outcome_done.status == 'interrupted'
    assert outcome_done.successful is False
    assert outcome_done.error == 'Execution outcome: interrupted (malformed or incomplete SSE)'

    # Subcase 2: Takeover after terminal verified decision
    chunks_verified = [
        _decision('verified'),
        _metrics(run_id='s-i2'),
        _takeover(teacher_model='t1'),
        _decision('verified'),
        'data: [DONE]\n\n',
    ]
    outcome_verified = read_outcome(chunks_verified)
    assert outcome_verified.status == 'interrupted'
    assert outcome_verified.successful is False
    assert outcome_verified.error == 'Execution outcome: interrupted (malformed or incomplete SSE)'

    # Subcase 3: Takeover after terminal satisfied decision
    chunks_satisfied = [
        _decision('satisfied'),
        _metrics(run_id='s-i3'),
        _takeover(teacher_model='t1'),
        _decision('satisfied'),
    ]
    outcome_satisfied = read_outcome(chunks_satisfied)
    assert outcome_satisfied.status == 'interrupted'
    assert outcome_satisfied.successful is False
    assert outcome_satisfied.error == 'Execution outcome: interrupted (malformed or incomplete SSE)'


# Case J: Teacher provider error
def test_matrix_j_teacher_provider_error():
    error_frame = 'event: error\ndata: {"error": "upstream model overloaded"}\n\n'
    chunks = [
        _event({'delta': 'Student executed tools.'}),
        _decision('unverified'),
        _metrics(run_id='student-j', action_receipts=[{'action_id': 'act-j'}]),
        _takeover(teacher_model='teacher-v1', student_failure='unverified'),
        error_frame,
    ]
    outcome = read_outcome(chunks)
    assert outcome.status == 'failed'
    assert outcome.successful is False
    assert outcome.error == 'Execution outcome: failed (provider error)'
    assert outcome.retry_safe is False
    assert outcome.receipts == [{'action_id': 'act-j'}]

    # Zero-dispatch provider error is retry-safe
    zero_dispatch_chunks = [
        _decision('unverified'),
        _takeover(teacher_model='teacher-v1', student_failure='unverified'),
        error_frame,
    ]
    zero_outcome = read_outcome(zero_dispatch_chunks)
    assert zero_outcome.status == 'failed'
    assert zero_outcome.retry_safe is True


# Case K: Teacher completion without DONE
def test_matrix_k_teacher_completion_without_done():
    chunks = [
        _event({'delta': 'Student work.'}),
        _decision('unverified'),
        _metrics(run_id='student-k'),
        _takeover(teacher_model='teacher-v1', student_failure='unverified'),
        _event({'delta': 'Teacher complete and final answer.'}),
        _decision('verified'),
        _metrics(run_id='teacher-k', parent_run_id='student-k'),
    ]
    outcome = read_outcome(chunks)
    assert outcome.status == 'completed'
    assert outcome.successful is True
    assert outcome.answer == 'Teacher complete and final answer.'
    assert outcome.run_id == 'teacher-k'
    assert outcome.parent_run_id == 'student-k'
    assert outcome.completion['status'] == 'verified'


# Case L: Student and teacher action receipts
def test_matrix_l_student_and_teacher_action_receipts():
    chunks = [
        _event({'type': 'tool_output', 'tool': 'bash', 'command': 'pytest', 'output': 'fail', 'exit_code': 1}),
        _decision('unverified'),
        _metrics(
            run_id='student-l',
            action_receipts=[{'action_id': 's_receipt_1', 'tool': 'bash'}],
            effect_assessments=[{'assessment_id': 'e1', 'impact': 'none'}],
        ),
        _takeover(teacher_model='teacher-v1', student_failure='tests failed'),
        _event({'type': 'tool_output', 'tool': 'write_file', 'command': 'fix.py', 'output': 'ok', 'exit_code': 0}),
        _event({'delta': 'Repaired code and tests passed.'}),
        _decision('verified'),
        _metrics(
            run_id='teacher-l',
            parent_run_id='student-l',
            action_receipts=[{'action_id': 't_receipt_2', 'tool': 'write_file'}],
            effect_assessments=[{'assessment_id': 'e2', 'impact': 'none'}],
        ),
        'data: [DONE]\n\n',
    ]
    outcome = read_outcome(chunks)
    assert outcome.status == 'completed'
    assert outcome.successful is True
    assert outcome.receipts == [
        {'action_id': 's_receipt_1', 'tool': 'bash'},
        {'action_id': 't_receipt_2', 'tool': 'write_file'},
    ]
    assert outcome.effect_assessments == [
        {'assessment_id': 'e1', 'impact': 'none'},
        {'assessment_id': 'e2', 'impact': 'none'},
    ]
    tools = [event['tool'] for event in outcome.tool_events]
    assert tools == ['bash', 'write_file']


# Case M: Student draft replacement
def test_matrix_m_student_draft_replacement():
    chunks = [
        _event({'delta': 'Early student draft text.'}),
        _event({'type': 'final_response', 'content': 'Superseded student answer.'}),
        _decision('unverified'),
        _metrics(run_id='student-m'),
        _takeover(teacher_model='teacher-v1', student_failure='incomplete verification'),
        _event({'delta': 'Authoritative teacher answer part 1. '}),
        _event({'delta': 'Authoritative teacher answer part 2.'}),
        _decision('verified'),
        _metrics(run_id='teacher-m', parent_run_id='student-m'),
        'data: [DONE]\n\n',
    ]
    outcome = read_outcome(chunks)
    assert outcome.status == 'completed'
    assert outcome.successful is True
    assert outcome.answer == 'Authoritative teacher answer part 1. Authoritative teacher answer part 2.'
    assert 'Student' not in outcome.answer
    assert 'draft' not in outcome.answer
    assert 'Superseded' not in outcome.answer


# Case N: Parent-child run identity
def test_matrix_n_parent_child_run_identity():
    # Explicit parent_run_id in teacher metrics
    chunks = [
        _metrics(run_id='student-alpha'),
        _takeover(teacher_model='teacher-model'),
        _decision('verified'),
        _metrics(run_id='teacher-omega', parent_run_id='student-alpha'),
        'data: [DONE]\n\n',
    ]
    outcome = read_outcome(chunks)
    assert outcome.run_id == 'teacher-omega'
    assert outcome.parent_run_id == 'student-alpha'

    # Implicit parent_run_id inference when omitted by teacher metrics
    chunks_omitted = [
        _metrics(run_id='student-beta'),
        _takeover(teacher_model='teacher-model'),
        _decision('verified'),
        _metrics(run_id='teacher-gamma'),
        'data: [DONE]\n\n',
    ]
    outcome_omitted = read_outcome(chunks_omitted)
    assert outcome_omitted.run_id == 'teacher-gamma'
    assert outcome_omitted.parent_run_id == 'student-beta'


# Case O: Repeated streaming observations
async def test_matrix_o_repeated_streaming_observations():
    reader = OutcomeReader()
    chunks = [
        _event({'delta': 'Draft 1.'}),
        _decision('unverified'),
        _metrics(run_id='s-o'),
        _takeover(teacher_model='t-o'),
        _event({'delta': 'Final 1.'}),
        _event({'delta': ' Final 2.'}),
        _decision('verified'),
        _metrics(run_id='t-o', parent_run_id='s-o'),
        'data: [DONE]\n\n',
    ]

    wire = ''.join(chunks)
    assert reader.segment == 0
    assert reader.is_teacher_segment is False

    # Feed byte by byte
    for char in wire:
        reader.feed(char)

    assert reader.segment == 1
    assert reader.is_teacher_segment is True
    outcome = reader.finish()
    assert outcome.status == 'completed'
    assert outcome.answer == 'Final 1. Final 2.'
    assert outcome.run_id == 't-o'
    assert outcome.parent_run_id == 's-o'

    # Test collect_stream_outcome async adapter with async generator
    async def chunk_stream():
        for c in chunks:
            yield c

    async_outcome = await collect_stream_outcome(chunk_stream())
    assert async_outcome.status == 'completed'
    assert async_outcome.answer == 'Final 1. Final 2.'
    assert async_outcome.run_id == 't-o'
    assert async_outcome.parent_run_id == 's-o'


# Case P: Headless scheduler and background consumption
async def test_matrix_p_headless_scheduler_and_background_consumption(monkeypatch):
    from src.task_scheduler import TaskScheduler
    from src import bg_monitor

    takeover_trace = [
        _event({'delta': 'Student erroneous draft.'}),
        _decision('unverified'),
        _metrics(run_id='s-p', action_receipts=[{'action_id': 'student_cmd'}]),
        _takeover(teacher_model='teacher-sota', student_failure='failed checks'),
        _event({'type': 'tool_output', 'tool': 'bash', 'command': 'cat output.txt', 'output': 'valid', 'exit_code': 0}),
        _event({'delta': 'Teacher verified deliverable.'}),
        _decision('verified'),
        _metrics(run_id='t-p', parent_run_id='s-p', action_receipts=[{'action_id': 'teacher_cmd'}]),
        'data: [DONE]\n\n',
    ]

    async def stream_loop(*args, **kwargs):
        for c in takeover_trace:
            yield c

    # 1. Headless TaskScheduler consumption
    monkeypatch.setattr('src.agent_runtime.canonical_adapter.stream_application_turn', stream_loop)
    monkeypatch.setattr('src.task_endpoint.resolve_task_candidates', lambda **kwargs: [])

    scheduler = TaskScheduler(session_manager=None)
    result = await scheduler._run_agent_loop('http://ep/v1', 'model', _task(), 's')
    assert result == 'Teacher verified deliverable.'
    assert 'Student' not in result
    assert result.outcome.status == 'completed'
    assert result.outcome.scheduler_status == 'success'
    assert result.outcome.run_id == 't-p'
    assert result.outcome.parent_run_id == 's-p'
    receipt_ids = [r['action_id'] for r in result.outcome.receipts]
    assert receipt_ids == ['student_cmd', 'teacher_cmd']

    # 2. Background monitor drain consumption
    monkeypatch.setattr('src.agent_runtime.canonical_adapter.stream_application_turn', stream_loop)
    sess = SimpleNamespace(endpoint_url='http://ep/v1', model='model', headers=None, context_length=0, id='s1', owner='admin')

    prose, tool_cards = await bg_monitor._drain_agent(sess, [])
    assert prose == 'Teacher verified deliverable.'
    assert len(tool_cards) == 1
    assert tool_cards[0]['tool'] == 'bash'


# Additional verification: Malformed takeover events are strictly rejected
@pytest.mark.parametrize('bad_payload', [
    {'type': 'teacher_takeover', 'teacher_model': 12345},
    {'type': 'teacher_takeover', 'student_failure': {'bad': 'dict'}},
    {'type': 'teacher_takeover', 'data': 'not-a-dict'},
    {'type': 'teacher_takeover', 'run_id': 999},
    {'type': 'teacher_takeover', 'parent_run_id': 888},
    {'type': 'teacher_takeover', 'teacher': 'not-a-bool'},
])
def test_invalid_takeover_payload_shapes_rejected(bad_payload):
    chunks = [
        _decision('unverified'),
        _event(bad_payload),
        _decision('verified'),
        'data: [DONE]\n\n',
    ]
    outcome = read_outcome(chunks)
    assert outcome.status == 'interrupted'
    assert outcome.successful is False
    assert outcome.error == 'Execution outcome: interrupted (malformed or incomplete SSE)'


# ---------------------------------------------------------------------------
# MUTATION AND REGRESSION CHECKS FOR TAKEOVER TRANSITION
# ---------------------------------------------------------------------------

def test_mutation_check_superseded_draft_cleared_on_transition():
    # If the draft clearing on takeover transition were removed, the superseded
    # student draft would contaminate the final outcome answer.
    reader = OutcomeReader()
    reader.feed(_event({'delta': 'Student partial answer.'}))
    assert reader.outcome.answer == 'Student partial answer.'
    reader.feed(_takeover(teacher_model='t1'))
    assert reader.outcome.answer == ''
    reader.feed(_event({'delta': 'Teacher pure answer.'}))
    assert reader.outcome.answer == 'Teacher pure answer.'
    reader.feed(_decision('verified'))
    outcome = reader.finish()
    assert outcome.answer == 'Teacher pure answer.'


def test_mutation_check_status_reset_allows_teacher_decision():
    # If _status were not reset on takeover, a student unverified status would
    # cause a subsequent teacher verified decision to be treated as malformed.
    reader = OutcomeReader()
    reader.feed(_decision('unverified'))
    assert reader._status == 'unverified'
    reader.feed(_takeover(teacher_model='t1'))
    assert reader._status is None
    reader.feed(_decision('verified'))
    assert reader._status == 'verified'
    assert reader._malformed is False
    outcome = reader.finish()
    assert outcome.status == 'completed'


def test_mutation_check_teacher_failure_never_inherits_student_success():
    # If student unverified (successful=True) is followed by teacher failure,
    # the outcome must be failed, never inheriting student completed_unverified.
    chunks = [
        _decision('unverified'),
        _metrics(run_id='s-1'),
        _takeover(teacher_model='t1'),
        _decision('failed'),
        _metrics(run_id='t-1', parent_run_id='s-1'),
        'data: [DONE]\n\n',
    ]
    outcome = read_outcome(chunks)
    assert outcome.status == 'failed'
    assert outcome.successful is False
    assert outcome.completion['status'] == 'failed'


def test_mutation_check_provider_error_sticky_across_takeover():
    # Provider error in student turn cannot be laundered by a teacher takeover.
    chunks = [
        'event: error\ndata: {"error": "rate limit"}\n\n',
        _takeover(teacher_model='t1'),
        _decision('verified'),
        'data: [DONE]\n\n',
    ]
    outcome = read_outcome(chunks)
    assert outcome.status == 'failed'
    assert outcome.successful is False
    assert outcome.error == 'Execution outcome: failed (provider error)'


def test_mutation_check_missing_teacher_decision_never_inherits_student_decision():
    # Missing teacher decision after student unverified must end as interrupted,
    # not completed_unverified.
    chunks = [
        _decision('unverified'),
        _metrics(run_id='s-1'),
        _takeover(teacher_model='t1'),
        _event({'delta': 'Unfinished teacher work.'}),
        'data: [DONE]\n\n',
    ]
    outcome = read_outcome(chunks)
    assert outcome.status == 'interrupted'
    assert outcome.successful is False
    assert outcome.completion is None
    assert outcome.error == 'Execution outcome: interrupted (stream ended without a trusted terminal outcome)'
