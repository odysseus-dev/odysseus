"""Client result projection preserves values, field precedence and caller state."""
import copy

import pytest

from backend.agent.tool_results import render_tool_output, tool_output_fields
from src.tool_types import ToolBlock


@pytest.mark.parametrize('tool,result,expected', [
    ('bash', {'stdout': '', 'stderr': '', 'error': 'timed out'}, 'timed out'),
    ('bash', {'stdout': 'stdout', 'stderr': 'stderr'}, 'stdout'),
    ('bash', {'output': '', 'content': 'ignored'}, ''),
    ('chat_with_model', {'response': 'answer', 'model': 'model-1'}, 'model-1: answer'),
    ('manage_notes', {'results': 'notes', 'error': 'bad'}, 'bad'),
    ('write_file', {'success': False, 'path': 'p', 'error': 'bad'}, 'Error: bad'),
    ('write_file', {'success': True, 'path': 'p', 'output': 'text'}, 'Written: p'),
    ('manage_memory', {'output': 'memory', 'memory_id': 'id-7', 'error': 'bad'}, 'memory\nMemory id: id-7'),
    ('manage_memory', {'output': 'id-7 memory', 'memory_id': 'id-7'}, 'id-7 memory'),
    ('create_session', {'session_id': 's-1', 'name': 'Work', 'error': 'bad'}, 'Session created: Work (id: s-1)'),
    ('create_document', {'action': 'create', 'title': 'Report', 'version': 2}, 'Document created: "Report" (v2)'),
    ('edit_document', {'action': 'edit', 'title': 'Report', 'applied': 0}, 'Document edited: "Report" (v?, 0 edit(s))'),
])
def test_display_precedence_and_no_executor_result_mutation(tool, result, expected):
    before = copy.deepcopy(result)
    output = render_tool_output(
        ToolBlock(tool, '{}'), result,
        is_doc_tool=tool in {'create_document', 'edit_document'}, _truncate=lambda text: text,
    )
    assert output == expected
    assert result == before


def test_truncation_collaborator_is_live_and_not_applied_to_document_summary():
    seen = []
    def truncate(value):
        seen.append(value)
        return 'short'
    assert render_tool_output(ToolBlock('bash', ''), {'output': 'long'}, is_doc_tool=False, _truncate=truncate) == 'short'
    assert render_tool_output(ToolBlock('bash', ''), {'error': 'error'}, is_doc_tool=False, _truncate=truncate) == 'short'
    assert seen == ['long', 'error']


def fields(tool, result, **overrides):
    options = dict(full_command='{}', tool_call_id='', is_doc_tool=False, _pending_ask_user_event=None)
    options.update(overrides)
    return tool_output_fields(ToolBlock(tool, options['full_command']), result, **options)


def test_projection_keeps_exact_call_ids_and_email_arguments_without_receipt_ownership():
    result = {'exit_code': 0, 'blocked': False, 'action_receipt': 'executor receipt is not authoritative'}
    before = copy.deepcopy(result)
    actual = fields('bulk_email', result, full_command='{"uids":["007"],"folder":"INBOX"}', tool_call_id='native-7')
    assert actual == {'tool_args': {'uids': ['007'], 'folder': 'INBOX'}, 'call_id': 'native-7', 'tool_call_id': 'native-7'}
    assert result == before


@pytest.mark.parametrize('command', ['{', '[]', 'null', '"value"'])
def test_invalid_or_nonobject_arguments_do_not_create_client_argument_fields(command):
    assert fields('bulk_email', {}, full_command=command) == {}


def test_false_zero_and_empty_ui_values_are_preserved_with_document_and_image_fields():
    result = {'ui_event': 'open_email_reply', 'state': False, 'body': '', 'uid': 'mail-7',
              'image_url': '', 'image_size': 0, 'images': [{'mimeType': 'image/png', 'data': 'encoded'}],
              'diff': '', 'memory_id': 0, 'task_id': None}
    before = copy.deepcopy(result)
    actual = fields('ui_control', result, _pending_ask_user_event={'question': 'Which?'})
    assert actual == {'ask_user': {'question': 'Which?'}, 'ui_event': 'open_email_reply',
                      'state': False, 'uid': 'mail-7', 'body': '', 'image_url': '', 'image_size': 0,
                      'screenshot': 'data:image/png;base64,encoded', 'memory_id': 0, 'diff': ''}
    assert result == before
    assert fields('bash', {}) == {}  # unrelated next request inherits nothing


def test_document_defaults_and_calendar_ids_are_projected_without_state_changes():
    assert fields('draft_email_reply', {'doc_id': 'draft-7'}) == {
        'doc_id': 'draft-7', 'document_action': 'create', 'document_title': '',
        'document_language': 'email', 'document_version': 1, 'document_content': '',
    }
    events = [{'uid': 'event-7'}]
    actual = fields('manage_calendar', {'uid': 'event-7', 'anchor': '#event-event-7', 'events': events})
    assert actual == {'uid': 'event-7', 'anchor': '#event-event-7', 'events': events}
