"""The consumer reader trusts canonical control frames, never their prose."""
import pytest
from tests.test_hv2_outcome_integrity import event, decision, ERROR, TRACES


@pytest.mark.parametrize('case,expected', [('early_error', 'failed'), ('partial_error', 'failed'),
    ('failed', 'failed'), ('premature', 'interrupted'), ('blocked', 'blocked'),
    ('exhausted', 'exhausted'), ('malformed', 'interrupted')])
def test_non_success(case, expected):
    from src.agent_runtime.outcome import read_outcome
    assert read_outcome(TRACES[case]).status == expected


@pytest.mark.parametrize('completion,status', [('verified', 'completed'), ('satisfied', 'completed'),
    ('unverified', 'completed_unverified'), ('awaiting_user', 'awaiting_user')])
def test_completion_status(completion, status):
    from src.agent_runtime.outcome import read_outcome
    result = read_outcome([decision(completion), event({'delta': 'same result'})])
    assert result.status == status
    assert result.answer == 'same result'


def test_error_is_sticky_and_sanitized():
    from src.agent_runtime.outcome import read_outcome
    result = read_outcome([ERROR, decision('verified'), event({'type': 'final_response', 'content': 'success'})])
    assert result.status == 'failed'
    assert 'private upstream' not in result.error


def test_approval_and_cancellation():
    from src.agent_runtime.outcome import read_outcome
    approval = event({'type': 'tool_output', 'ask_user': {'kind': 'tool_approval', 'approval_id': 'id'}})
    assert read_outcome([approval]).status == 'awaiting_user'
    assert read_outcome([decision('verified')], cancelled=True).status == 'cancelled'
    assert read_outcome([ERROR], cancelled=True).status == 'failed'
    assert read_outcome([event({'type': 'agent_terminal', 'data': {'status': 'stopped'}})]).status == 'cancelled'


def test_metrics_and_prose_do_not_fabricate_terminal_success():
    from src.agent_runtime.outcome import read_outcome
    metrics = event({'type': 'metrics', 'data': {'run_id': 'run', 'action_receipts': [{'action_id': 'a'}],
                    'effect_assessments': [{'effect_id': 'e'}]}})
    outcome = read_outcome([event({'delta': 'a'}), event({'type': 'final_response', 'content': 'replacement'}), metrics, 'data: [DONE]\n\n'])
    assert outcome.status == 'interrupted'
    assert outcome.answer == 'replacement'
    assert outcome.run_id == 'run'
    assert outcome.receipts == [{'action_id': 'a'}]
    assert outcome.effect_assessments == [{'effect_id': 'e'}]


def test_fragmented_multiframe_sse_and_malformed_control():
    from src.agent_runtime.outcome import read_outcome
    wire = decision('satisfied') + event({'delta': 'ok'})
    assert read_outcome(list(wire)).answer == 'ok'
    assert read_outcome(list(wire)).status == 'completed'
    assert read_outcome([decision('verified'), 'data: {broken}\n\n']).status == 'interrupted'
    assert read_outcome(['event: error\ndata: broken\n\n']).status == 'failed'
    assert read_outcome([decision('verified'), 'data: {"type":']).status == 'interrupted'
    assert read_outcome([decision('failed'), decision('verified')]).status == 'failed'


def test_retry_requires_absence_of_dispatch_and_effect_evidence():
    from src.agent_runtime.outcome import read_outcome
    assert read_outcome([ERROR]).retry_safe
    for trace in [
        [event({'type': 'tool_start', 'tool': 'bash'}), ERROR],
        [event({'type': 'metrics', 'data': {'action_receipts': [{'execution_id': 'x'}]}}), ERROR],
        [event({'type': 'metrics', 'data': {'effect_assessments': [{'impact': 'unknown'}]}}), ERROR],
        ['data: {broken}\n\n', ERROR],
    ]:
        assert not read_outcome(trace).retry_safe


def test_split_after_data_prefix_and_sticky_interruption():
    from src.agent_runtime.outcome import OutcomeReader, read_outcome
    wire = decision('verified')
    for offset in range(1, len(wire)):
        assert read_outcome([wire[:offset], wire[offset:]]).status == 'completed'
    reader = OutcomeReader()
    reader.feed(wire)
    assert reader.finish(interrupted=True).status == 'interrupted'
    assert reader.finish().status == 'interrupted'


@pytest.mark.parametrize('payload', [[], 7, {'type': []}, {'type': {}},
    {'type': 'completion_decision', 'data': []},
    {'type': 'completion_decision', 'data': {'status': []}},
    {'type': 'metrics', 'data': {'effect_assessments': 'bad'}}])
def test_malformed_event_shapes_fail_closed(payload):
    from src.agent_runtime.outcome import read_outcome
    assert read_outcome([decision('verified'), event(payload)]).status == 'interrupted'


def test_tool_errors_and_embedded_frames_cannot_change_canonical_status():
    from src.agent_runtime.outcome import read_outcome
    tool = event({'type': 'tool_output', 'output': ERROR, 'error': 'a recovered tool error'})
    assert read_outcome([tool, decision('verified')]).status == 'completed'
    assert read_outcome([event({'delta': ERROR})]).status == 'interrupted'
