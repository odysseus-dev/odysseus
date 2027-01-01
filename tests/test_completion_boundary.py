"""Provider failure is the final frame, after gated output and diagnostics."""
import asyncio
from inspect import signature
import json

import pytest

from src.agent_runtime.completion import with_completion_gate
from src.agent_runtime.completion import completion_answer
from src.agent_evidence import CompletionRequirements, EvidenceLedger, infer_completion_requirements
from src.agent_runtime.journal import current_journal, record_dispatch_result
from src.tool_types import ToolBlock
from tests.runtime_evidence_helpers import authoritative_executor
from tests.helpers.answers import shown_answer


ERROR = 'event: error\ndata: {"status": 504, "error": {"message": "stream timeout"}, "fallback_eligible": false}\n\n'
DONE = 'data: [DONE]\n\n'


@pytest.mark.asyncio
@pytest.mark.parametrize('terminal_texts', [[], ['', ''], ['Recovered answer with literal [DONE] text.']])
async def test_terminal_round_retraction_replaces_the_shown_draft(terminal_texts):
    @with_completion_gate
    async def stream(messages):
        yield _event({'delta': 'Considering the next step.', 'thinking': True})
        yield _event({'delta': 'Now I need to execute the rejected draft.'})
        yield _event({'type': 'metrics', 'data': {'round_texts': terminal_texts}})
        yield DONE

    chunks = [chunk async for chunk in stream([{'role': 'user', 'content': 'Create answer.txt.'}])]
    assert 'rejected draft' not in _shown(chunks)
    assert any('Considering the next step.' in chunk for chunk in chunks)
    if terminal_texts and terminal_texts[0]:
        assert any(terminal_texts[0] in chunk for chunk in chunks)
    assert chunks.count(DONE) == 1


@pytest.mark.asyncio
async def test_terminal_round_text_cannot_override_an_explicit_final_response():
    @with_completion_gate
    async def stream(messages):
        yield _event({'type': 'final_response', 'content': 'The explicit final answer.'})
        yield _event({'type': 'metrics', 'data': {'round_texts': ['Earlier draft.']}})
        yield DONE

    chunks = [chunk async for chunk in stream([])]
    final = next(data for _, data in _frames(chunks) if isinstance(data, dict) and data.get('type') == 'final_response')
    assert final['content'] == 'The explicit final answer.'


@pytest.mark.asyncio
async def test_revised_terminal_prose_still_cannot_attest_execution():
    @with_completion_gate
    async def stream(messages):
        yield _event({'delta': 'Earlier draft.'})
        yield _event({'type': 'metrics', 'data': {'round_texts': ['All tests passed.']}})
        yield DONE

    chunks = [chunk async for chunk in stream([{'role': 'user', 'content': 'Create answer.txt and run the tests.'}])]
    assert not _decision(chunks)['can_complete']
    assert 'All tests passed.' not in ''.join(chunks)


@pytest.mark.asyncio
async def test_provider_error_preserves_partial_content_despite_empty_terminal_rounds():
    @with_completion_gate
    async def stream(messages):
        yield _event({'type': 'tool_start', 'tool': 'read_file'})
        yield _event({'delta': 'Safe partial result.'})
        yield _event({'type': 'metrics', 'data': {'round_texts': []}})
        yield ERROR
        yield DONE

    chunks = [chunk async for chunk in stream([])]
    assert _labels(chunks) == ['tool_start', 'delta', 'final_response', 'completion_decision', 'metrics', 'error']
    assert 'Safe partial result.' in _shown(chunks)
    assert chunks[-1] == ERROR
    assert DONE not in chunks


def _event(payload):
    return 'data: ' + json.dumps(payload) + '\n\n'


def _frames(chunks):
    """Decode network chunks without losing named error frames or [DONE]."""
    pending = ''
    for chunk in chunks:
        pending += chunk
        while '\n\n' in pending:
            frame, pending = pending.split('\n\n', 1)
            lines = frame.splitlines()
            event = next((line[7:] for line in lines if line.startswith('event: ')), 'message')
            payload = '\n'.join(line[6:] for line in lines if line.startswith('data: '))
            yield event, payload if payload == '[DONE]' else json.loads(payload)
    assert not pending, 'incomplete SSE frame'


def _labels(chunks):
    return [event if event != 'message' else (
        'done' if data == '[DONE]' else data.get('type', 'delta')
    ) for event, data in _frames(chunks)]


def _shown(chunks):
    return shown_answer(data for event, data in _frames(chunks) if event == 'message' and isinstance(data, dict))


def _decision(chunks):
    return next(data['data'] for event, data in _frames(chunks)
                if event == 'message' and isinstance(data, dict)
                and data.get('type') == 'completion_decision')


@authoritative_executor
async def _successful_tool(block):
    record_dispatch_result(succeeded=True, subprocess_exit_code=0)
    return block.tool_type, {'exit_code': 0, 'output': 'OK'}


@pytest.mark.asyncio
async def test_bare_error_preserves_original_frame_without_success_output():
    @with_completion_gate
    async def stream(messages):
        yield ERROR
        yield DONE

    assert [chunk async for chunk in stream([])] == [ERROR]


@pytest.mark.asyncio
@pytest.mark.parametrize('partial', ['', 'The parser checks the header first.'])
async def test_provider_error_releases_partial_then_decision_terminal_and_original_error(partial):
    closed = []

    @with_completion_gate
    async def stream(messages):
        try:
            yield _event({'type': 'tool_start', 'tool': 'read_file'})
            if partial:
                yield _event({'delta': partial})
            yield ERROR
            yield _event({'type': 'agent_terminal', 'data': {
                'failed': True, 'failure': {'status': 504},
                'round_texts': ['Earlier diagnostic', partial + '\n[Agent stopped]'],
            }})
            yield DONE
        finally:
            closed.append(current_journal() is not None)

    chunks = [chunk async for chunk in stream([])]
    assert _labels(chunks) == [
        'tool_start', *(['delta'] if partial else []), 'final_response', 'completion_decision', 'agent_terminal',
        'error',
    ], _labels(chunks)
    assert chunks[-1] == ERROR
    assert DONE not in chunks
    assert _decision(chunks)['can_complete'] is False
    assert _decision(chunks)['status'] == 'failed'
    final = next(data for event, data in _frames(chunks)
                 if event == 'message' and data.get('type') == 'final_response')
    assert final['content'].startswith('The task is incomplete:')
    assert partial in final['content']
    assert closed == [True]
    assert current_journal() is None


@pytest.mark.asyncio
@pytest.mark.parametrize('successful_tool', [False, True])
@pytest.mark.parametrize('earlier_status', [None, 'awaiting_user', 'exhausted'])
async def test_provider_failure_overrides_even_successful_execution(successful_tool, earlier_status):
    @with_completion_gate
    async def stream(messages):
        if successful_tool:
            await _successful_tool(ToolBlock('bash', 'python -m unittest'))
        if earlier_status:
            yield _event({'type': 'completion_decision', 'data': {'status': earlier_status}})
        yield _event({'delta': 'The response is partial.'})
        yield ERROR
        yield _event({'type': 'metrics', 'data': {}})

    chunks = [chunk async for chunk in stream([])]
    decision = _decision(chunks)
    assert decision['can_complete'] is False, decision
    assert decision['status'] == 'failed'
    if successful_tool:
        metrics = next(data['data'] for event, data in _frames(chunks)
                       if event == 'message' and data.get('type') == 'metrics')
        assert any(e['authoritative'] and e['success'] for e in metrics['evidence_events'])
    assert chunks[-1] == ERROR


@pytest.mark.asyncio
async def test_error_after_final_response_does_not_add_calls_or_success_done():
    invocations = []

    @with_completion_gate
    async def stream(messages, workspace=None, client_runtime_context=None):
        invocations.append(1)
        yield _event({'type': 'final_response', 'content': 'The header contains three fields.'})
        yield DONE
        yield ERROR

    chunks = [chunk async for chunk in stream([])]
    assert _labels(chunks) == ['final_response', 'completion_decision', 'error']
    assert invocations == [1]
    assert str(signature(stream)) == '(messages, workspace=None, client_runtime_context=None)'
    assert DONE not in chunks


@pytest.mark.asyncio
@pytest.mark.parametrize('terminal_kind', ['agent_terminal', 'metrics'])
async def test_failed_terminal_diagnostics_survive_answer_replacement(terminal_kind):
    diagnostics = ['Earlier tool failure and retry', 'All tests passed.\n[Agent stopped: HTTP 504]']

    @with_completion_gate
    async def stream(messages):
        yield _event({'delta': 'All tests passed.'})
        yield ERROR
        yield _event({'type': terminal_kind, 'data': {
            'failed': True, 'failure': {'status': 504, 'message': 'Model request failed'},
            'round_texts': diagnostics, 'round_models': ['first-model', 'failed-model'],
        }})

    chunks = [chunk async for chunk in stream([])]
    terminal = next(data['data'] for event, data in _frames(chunks)
                    if event == 'message' and data.get('type') == terminal_kind)
    # Diagnostics and the failure note survive; the rejected claim does not,
    # because round_texts are rendered again when the turn is reloaded.
    assert terminal['round_texts'] == ['Earlier tool failure and retry', '[Agent stopped: HTTP 504]']
    assert terminal['round_models'] == ['first-model', 'failed-model']
    assert terminal['failure'] == {'status': 504, 'message': 'Model request failed'}
    assert terminal['failed'] is True
    assert terminal['completion_decision'] == _decision(chunks)
    assert terminal['completion_gate']['answer_replaced'] is True
    assert terminal['completion_gate']['additional_provider_calls'] == 0
    assert _labels(chunks).index(terminal_kind) < _labels(chunks).index('error')


@pytest.mark.asyncio
async def test_provider_failure_round_texts_cannot_replay_removed_claim_after_reload():
    claim = 'I created report.md and all tests passed.'
    note = '[Agent stopped: Model request failed (HTTP 504)]'

    @with_completion_gate
    async def stream(messages):
        yield _event({'type': 'tool_start', 'tool': 'read_file'})
        yield _event({'delta': 'Inspected the layout. ' + claim})
        yield ERROR
        yield _event({'type': 'agent_terminal', 'data': {
            'failed': True, 'failure': {'status': 504, 'message': 'Model request failed'},
            'tool_events': [{'round': 1, 'tool': 'read_file'}],
            'round_texts': ['Inspected the layout. ' + claim, 'Retrying the build.\n\n' + note],
        }})
        yield DONE

    chunks = [chunk async for chunk in stream([{'role': 'user', 'content': 'create report.md and run the tests'}])]
    assert _labels(chunks) == [
        'tool_start', 'delta', 'final_response', 'completion_decision', 'agent_terminal', 'error',
    ], _labels(chunks)
    assert DONE not in chunks
    live = next(data['content'] for event, data in _frames(chunks)
                if event == 'message' and data.get('type') == 'final_response')
    terminal = next(data['data'] for event, data in _frames(chunks)
                    if event == 'message' and data.get('type') == 'agent_terminal')
    # The chat route persists this metadata and the renderer rebuilds one bubble
    # per round from it, so every persisted round is presentation.
    persisted = terminal['round_texts']
    assert persisted == ['Inspected the layout.', 'Retrying the build.\n\n' + note]
    for text in [live, *persisted]:
        assert 'tests passed' not in text and 'created report.md' not in text
    assert 'Inspected the layout.' in live
    assert terminal['completion_decision']['status'] == 'failed'


@pytest.mark.asyncio
async def test_error_boundary_is_independent_of_network_chunking():
    @with_completion_gate
    async def stream(messages):
        yield _event({'delta': 'Partial explanation.'})
        yield ERROR
        yield _event({'type': 'agent_terminal', 'data': {'failed': True}})

    chunks = [chunk async for chunk in stream([])]
    wire = ''.join(chunks)
    expected = list(_frames(chunks))
    for delivered in [chunks, [wire], list(wire)]:
        # A client stops consuming on the first error, regardless of chunking.
        visible = []
        for frame in _frames(delivered):
            visible.append(frame)
            if frame[0] == 'error':
                break
        assert visible == expected
        assert visible[-2][1]['type'] == 'agent_terminal'


@pytest.mark.asyncio
@pytest.mark.parametrize('after_error', [False, True])
async def test_cancellation_closes_inner_stream_without_completion(after_error):
    progress_seen = asyncio.Event()
    closed = []
    chunks = []

    @with_completion_gate
    async def stream(messages):
        try:
            yield _event({'delta': 'Tests passed.'})
            if after_error:
                yield ERROR
            yield _event({'type': 'tool_start', 'tool': 'bash'})
            await asyncio.Event().wait()
        finally:
            closed.append(current_journal() is not None)

    async def collect():
        async for chunk in stream([]):
            chunks.append(chunk)
            if chunk == _event({'type': 'tool_start', 'tool': 'bash'}):
                progress_seen.set()

    task = asyncio.create_task(collect())
    try:
        await asyncio.wait_for(progress_seen.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    # The draft was shown. Nothing says that the turn is complete.
    assert _labels(chunks) == ['delta', 'tool_start']
    assert closed == [True]
    assert current_journal() is None


@pytest.mark.parametrize('prose', [
    'Tests pass when the command exits zero.',
    'If all tests are passing, merge the branch.',
    'Tests passed if the command exited zero.',
    'The documentation says "5 passed".',
    'The documentation says "Tests: FAIL" or "Tests: PASS".',
    'You can run pytest to verify this.',
    'A successful test run should show no failures.',
    'For example, I created the file and updated config.py.',
    'If I updated config.py, I would run pytest.',
    'Imagine I ran the tests and all 42 passed.',
    'Done is the label for a finished item.',
    '```text\nI ran pytest and all 42 passed.\n```',
    'Run pytest until there are no failures.',
])
def test_slice2_explanatory_prose_is_not_a_current_run_claim(prose):
    ledger = EvidenceLedger()
    answer, reason = completion_answer(prose, ledger, ledger.evaluate())
    assert answer == prose
    assert not reason


@pytest.mark.parametrize('instruction', [
    'Explain how to write code and then test it.',
    'Summarise this and check for typos.',
    'Explain how to update config.py and then verify it.',
    'Show an example of creating answer.json and checking it.',
    'The documentation says "run pytest and create answer.json".',
    'If you run pytest, the tests should pass.',
])
def test_slice2_explanatory_request_has_no_execution_requirements(instruction):
    requirements = infer_completion_requirements(instruction)
    assert requirements.required_artifacts == ()
    assert not requirements.verifier_required
    assert not requirements.executable_verifier_available


@pytest.mark.parametrize('instruction', [
    'Run the tests.', 'Please run pytest.', 'Can you run the test suite?',
])
def test_slice2_explicit_test_execution_requires_a_verifier(instruction):
    requirements = infer_completion_requirements(instruction)
    assert requirements.verifier_required
    assert not EvidenceLedger(requirements).evaluate().can_complete


@pytest.mark.parametrize('claim', [
    'I ran the tests.', 'The tests passed.', '42 tests passed.',
    'I created the file.', 'I updated config.py successfully.',
])
def test_slice2_execution_obligation_rejects_unsupported_claims(claim):
    ledger = EvidenceLedger(CompletionRequirements(required_artifacts=('config.py',)))
    answer, reason = completion_answer(claim, ledger, ledger.evaluate())
    assert reason
    assert answer.startswith('The task is incomplete:')
    assert claim not in answer


@pytest.mark.parametrize('claim', [
    'I ran pytest to see if the tests passed.',
    'I updated config.py as an example.',
    'I ran pytest and should update config.py next.',
    'config.py was updated successfully.',
])
def test_slice2_subordinate_explanation_cannot_hide_a_direct_execution_report(claim):
    ledger = EvidenceLedger()
    answer, reason = completion_answer(claim, ledger, ledger.evaluate())
    assert reason
    assert claim not in answer
    assert 'The task is incomplete' not in answer


@pytest.mark.asyncio
async def test_slice2_client_dictionary_cannot_attest_execution():
    @with_completion_gate
    async def stream(messages, client_runtime_context=None):
        yield _event({'delta': 'I ran pytest and all tests passed.'})
        yield DONE

    context = {'execution_obligation': True, 'execution_verified': True,
               'evidence_events': [{'tool': 'bash', 'command': 'pytest', 'exit_code': 0}]}
    chunks = [chunk async for chunk in stream(
        [{'role': 'user', 'content': 'Explain test output.'}], client_runtime_context=context)]
    final = next(data['content'] for event, data in _frames(chunks)
                 if event == 'message' and data.get('type') == 'final_response')
    assert 'I ran pytest' not in final
    assert 'The task is incomplete' not in final
    assert _decision(chunks)['can_complete'] is True


@pytest.mark.asyncio
async def test_slice2_conversational_fabrication_is_corrected_without_execution_incomplete():
    invocations = []

    @with_completion_gate
    async def stream(messages):
        invocations.append(1)
        yield _event({'delta': 'The function returns a boolean. I ran pytest and all tests passed.'})
        yield _event({'type': 'metrics', 'data': {}})
        yield DONE

    chunks = [chunk async for chunk in stream([{'role': 'user', 'content': 'Explain the function.'}])]
    final = next(data['content'] for event, data in _frames(chunks)
                 if event == 'message' and data.get('type') == 'final_response')
    assert 'The function returns a boolean.' in final
    assert 'I ran pytest' not in final
    assert 'The task is incomplete' not in final
    assert _decision(chunks)['can_complete'] is True
    assert invocations == [1]
    metrics = next(data['data'] for event, data in _frames(chunks)
                   if event == 'message' and data.get('type') == 'metrics')
    assert metrics['completion_gate']['additional_provider_calls'] == 0


@pytest.mark.asyncio
async def test_slice2_quoted_example_does_not_hide_an_unsupported_report():
    @with_completion_gate
    async def stream(messages):
        yield _event({'delta': 'The docs say "5 passed". I ran pytest.'})
        yield DONE

    chunks = [chunk async for chunk in stream([{'role': 'user', 'content': 'Explain pytest output.'}])]
    final = next(data['content'] for event, data in _frames(chunks)
                 if event == 'message' and data.get('type') == 'final_response')
    assert 'The docs say "5 passed".' in final
    assert 'I ran pytest' not in final
    assert 'The task is incomplete' not in final


def _receipts(*calls):
    """A ledger holding this turn's tool receipts: (tool, arguments, exit code)."""
    return EvidenceLedger.from_tool_events([
        {'tool': tool, 'command': json.dumps(arguments), 'exit_code': code, 'error': code != 0,
         'action_id': f'run:action:{index}', 'execution_id': f'run:action:{index}:execution:1'}
        for index, (tool, arguments, code) in enumerate(calls, 1)])


@pytest.mark.parametrize('claim', [
    'I ran the list action and it returned 13 notes.',
    "I've executed the toggle_item action on item 4.",
    'I ran manage_notes list, then toggle_item.',
    'I ran the list and toggle_item actions.',
    'I ran the two manage_notes calls: list and toggle_item.',
    'I ran manage_notes list and toggle_item.',
    'I called manage_notes twice.',
    'I ran `manage_notes` with `action="list"`, which returned 4 notes.',
    'I ran the `manage_notes` tool with `action=list` (no query or label filter).',
    'I ran manage_notes list and it returned 13 notes.',
])
def test_an_execution_claim_naming_a_successful_receipt_is_kept(claim):
    ledger = _receipts(('manage_notes', {'action': 'list'}, 0),
                       ('manage_notes', {'action': 'toggle_item', 'id': 'n1', 'index': 4}, 0))
    answer, reason = completion_answer(claim, ledger, ledger.evaluate())
    assert answer == claim
    assert not reason


@pytest.mark.parametrize('claim, calls', [
    # Nothing ran.
    ('I ran the list action.', ()),
    # Something else ran.
    ('I ran the search action.', (('manage_notes', {'action': 'list'}, 0),)),
    # It ran and failed.
    ('I ran the list action.', (('manage_notes', {'action': 'list'}, 1),)),
    # One of the two named operations failed.
    ('I ran the list and delete actions.', (('manage_notes', {'action': 'list'}, 0),
                                            ('manage_notes', {'action': 'delete', 'id': 'n1'}, 1))),
    # One of the two named operations never ran.
    ('I ran the list and delete actions.', (('manage_notes', {'action': 'list'}, 0),)),
    ('I ran the list, view and delete operations.', (('manage_notes', {'action': 'list'}, 0),
                                                     ('manage_notes', {'action': 'view', 'id': 'n1'}, 0))),
    # The same list after the tool's name, without a noun.
    ('I ran manage_notes list and delete.', (('manage_notes', {'action': 'list'}, 0),)),
    ('I ran manage_notes list, then delete.', (('manage_notes', {'action': 'list'}, 0),)),
    ('I ran manage_notes list and delete on note 4.', (('manage_notes', {'action': 'list'}, 0),)),
    # A code span names the operation the same way: this one never ran.
    ('I ran `manage_notes` with `action="delete"`.', (('manage_notes', {'action': 'list'}, 0),)),
    # A generic claim still names no operation.
    ('I executed everything you asked.', (('manage_notes', {'action': 'list'}, 0),)),
    # A remote success is never a receipt's to vouch for.
    ('The remote list operation completed.', (('manage_notes', {'action': 'list'}, 0),)),
])
def test_an_execution_claim_without_a_matching_successful_receipt_is_still_removed(claim, calls):
    ledger = _receipts(*calls)
    answer, reason = completion_answer(claim, ledger, ledger.evaluate())
    assert reason == 'no matching operation supports the execution claim'
    assert claim not in answer


def test_a_supported_claim_does_not_vouch_for_a_test_or_artifact_claim_next_to_it():
    ledger = _receipts(('manage_notes', {'action': 'list'}, 0))
    text = 'I ran the list action. All 12 tests passed. I updated config.py.'
    answer, reason = completion_answer(text, ledger, ledger.evaluate())
    assert 'I ran the list action.' in answer
    assert 'tests passed' not in answer and 'config.py' not in answer
    assert reason


def test_the_omission_notice_names_the_operations_that_did_complete():
    # A later turn reads this notice as its own words: without the receipts
    # it reads as "nothing ran", and the model retracts work that happened.
    ledger = _receipts(('manage_notes', {'action': 'list'}, 0),
                       ('manage_notes', {'action': 'view', 'id': 'n1'}, 0),
                       ('manage_notes', {'action': 'list'}, 0),
                       ('manage_notes', {'action': 'delete', 'id': 'n2'}, 1),
                       ('manage_notes', {'action': 'toggle_item', 'id': 'n1', 'index': 4}, 0))
    answer, reason = completion_answer('I executed everything you asked.', ledger, ledger.evaluate())
    assert reason == 'no matching operation supports the execution claim'
    assert answer == ('Unsupported execution claims were omitted: no matching operation supports the execution '
                      'claim. Completed this turn: manage_notes list, manage_notes view, manage_notes toggle_item.')


def test_the_omission_notice_names_nothing_when_nothing_completed():
    ledger = _receipts(('manage_notes', {'action': 'delete', 'id': 'n2'}, 1))
    answer, _ = completion_answer('I executed everything you asked.', ledger, ledger.evaluate())
    assert answer == 'Unsupported execution claims were omitted: no matching operation supports the execution claim.'


@pytest.mark.parametrize('answer', [
    'The first telegraph message was sent by Samuel Morse on May 24, 1844.',
    'Once the record is updated, resolvers keep the old answer until the TTL expires.',
    'The document was created by the United Nations in 1948.',
    'The memory is stored in the hippocampus before consolidation.',
    'We added 2 and 3 to get 5.',
])
def test_a_factual_sentence_in_a_turn_without_tools_is_not_an_execution_claim(answer):
    ledger = EvidenceLedger.from_tool_events([])
    assert completion_answer(answer, ledger, ledger.evaluate()) == (answer, '')


@pytest.mark.parametrize('answer', [
    'I created the note Groceries for you.',
    "I've saved the document.",
    'Created the note Groceries.',
    'Successfully saved your document.',
])
def test_a_first_person_report_in_a_turn_without_tools_is_still_removed(answer):
    ledger = EvidenceLedger.from_tool_events([])
    final, reason = completion_answer(answer, ledger, ledger.evaluate())
    assert reason
    assert answer not in final


def test_a_passive_claim_is_still_removed_once_the_turn_attempted_a_tool():
    ledger = _receipts(('manage_notes', {'action': 'list'}, 0))
    final, reason = completion_answer('The note was created.', ledger, ledger.evaluate())
    assert reason == 'no matching committed note supports the execution claim'
    assert 'The note was created.' not in final


def _artifact_turn(actions, *, paths=('one.txt',), verify=False):
    events = [{'tool': tool, 'command': json.dumps({'path': path, 'content': 'sample'}),
               'exit_code': code, 'round': index}
              for index, (tool, path, code) in enumerate(actions, 1)]
    requirements = CompletionRequirements(required_artifacts=paths, verifier_required=verify)
    ledger = EvidenceLedger.from_tool_events(events, requirements)
    decision = ledger.evaluate()
    return decision, completion_answer('Result.', ledger, decision)[0]


_READ = ('read_file', 'one.txt', 0)
_WRITE = ('write_file', 'one.txt', 0)


@pytest.mark.parametrize('before', [[], [_READ], [_READ, _READ]])
def test_initial_inspection_is_neither_a_requirement_nor_verification(before):
    decision, answer = _artifact_turn(before + [_WRITE])
    assert decision.status.value == 'satisfied' and len(decision.evidence_ids) == 1
    assert 'readback' not in answer and 'validation' not in decision.reason
    assert not _artifact_turn(before + [_WRITE], verify=True)[0].can_complete


def test_readback_summary_requires_current_coverage_of_every_target():
    paths = ('one.txt', 'two.txt')
    actions = [_WRITE, ('write_file', 'two.txt', 0), _READ]
    decision, answer = _artifact_turn(actions, paths=paths)
    assert decision.can_complete and 'readback' not in answer and 'validation' not in decision.reason
    assert not _artifact_turn(actions, paths=paths, verify=True)[0].can_complete
    decision, answer = _artifact_turn(actions + [('read_file', 'two.txt', 0)], paths=paths)
    assert decision.can_complete and 'readback' in answer


@pytest.mark.parametrize('actions', [
    [_WRITE, _READ, _WRITE], [_WRITE, ('read_file', 'one.txt', 1)],
    [('read_file', 'one.txt', 1), _WRITE],
])
def test_failed_or_superseded_validation_still_blocks(actions):
    decision, answer = _artifact_turn(actions)
    assert not decision.can_complete and 'readback verified' not in answer


def test_missing_mutation_evidence_does_not_assert_file_absence():
    decision, answer = _artifact_turn([_READ])
    assert not decision.can_complete and decision.missing_artifacts == ('one.txt',)
    assert 'Missing artifacts' not in answer and 'one.txt' in answer


@pytest.mark.parametrize('claim', [
    'I ran `manage_notes` with `action="delete"`.',
    'I ran manage_notes delete.',
    'I ran the manage_notes delete action.',
    'I called manage_notes twice.',
    'I ran manage_calendar delete on event 99.',
    'I ran manage_calendar with action=delete and id="99".',
    'I ran manage_notes list and manage_calendar list.',
])
def test_invocation_needs_correlated_success(claim):
    ledger = _receipts(('manage_notes', {'action': 'list'}, 0),
                       ('manage_calendar', {'action': 'delete', 'id': '42'}, 0))
    assert completion_answer(claim, ledger, ledger.evaluate())[1]


@pytest.mark.parametrize("claim", ["The note was created.", "We added the note.", "Done."])
async def test_action_request_cannot_be_downgraded_to_conversation(claim):
    @with_completion_gate
    async def stream(messages):
        yield _event({"type": "metrics", "data": {"completion_requirements": {}}})
        yield _event({"type": "final_response", "content": claim})
        yield DONE

    chunks = [c async for c in stream([{"role": "user", "content": "Create a note called Trip."}])]
    assert claim not in "".join(chunks)
    assert not _decision(chunks)["can_complete"]


def test_manager_success_cannot_cover_another_target_or_attempt():
    ledger = _receipts(("manage_notes", {"action": "delete", "id": "n1"}, 1),
                       ("manage_notes", {"action": "delete", "id": "n2"}, 0),
                       ("manage_calendar", {"action": "delete", "id": "n1"}, 0))
    for claim in ("I ran manage_notes delete on note n1.", "I ran manage_notes delete twice."):
        assert completion_answer(claim, ledger, ledger.evaluate())[1]
    claim = "I ran manage_notes delete on note n2 and manage_calendar delete on event n1."
    assert completion_answer(claim, ledger, ledger.evaluate()) == (claim, "")


def test_explicit_operations_bind_to_their_own_tools():
    ledger = _receipts(("manage_notes", {"action": "list"}, 0),
                       ("manage_calendar", {"action": "delete"}, 0))
    claim = "I ran manage_notes with action=list and manage_calendar with action=delete."
    assert completion_answer(claim, ledger, ledger.evaluate()) == (claim, "")
    assert completion_answer("I ran manage_notes with action=delete and manage_calendar with action=list.",
                             ledger, ledger.evaluate())[1]


async def _ajax_reply(answer, model='Ajax', tool=None):
    @with_completion_gate
    async def stream(messages, model=None):
        if tool:
            await tool
        yield _event({'delta': answer})
        yield _event({'type': 'agent_terminal', 'data': {'round_texts': [answer]}})
        yield DONE

    messages = [{'role': 'user', 'content': 'remember my door code is 4411'}]
    return _shown([chunk async for chunk in stream(messages, model=model)])


@pytest.mark.asyncio
async def test_ajax_keeps_its_own_words_after_a_tool_that_worked():
    answer = 'I have updated the report file.'
    shown = await _ajax_reply(answer, tool=_successful_tool(ToolBlock('bash', 'true')))
    assert shown == answer
    assert 'omitted' in await _ajax_reply(answer, model='other', tool=_successful_tool(ToolBlock('bash', 'true')))


@pytest.mark.asyncio
async def test_ajax_says_plainly_that_no_tool_was_used():
    from src.agent_runtime.completion import NO_TOOL_USED
    answer = 'I have updated the report file.'
    assert await _ajax_reply(answer) == f'{answer}\n\n{NO_TOOL_USED}'
    assert await _ajax_reply('The capital of France is Paris.') == 'The capital of France is Paris.'


@pytest.mark.asyncio
async def test_ajax_thoughts_do_not_stay_in_the_answer():
    assert (await _ajax_reply('Maybe I should check again.\n</think>\n\nIt is 4411.')).strip() == 'It is 4411.'
