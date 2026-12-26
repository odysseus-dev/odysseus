"""Safe error projection is independent of compact stream recovery state."""
import json

import jsonschema

from backend.agent.compact_errors import public_tool_error, schema_argument_hint


def test_schema_hint_is_rebuilt_from_schema_without_exception_diagnostics():
    schema = {
        'type': 'object',
        'properties': {'action': {'type': 'string', 'enum': ['open', 'close']}},
        'required': ['action'],
        'additionalProperties': False,
    }
    assert schema_argument_hint({}, schema) == (
        "Missing required argument: 'action'. Correct the call using the offered tool schema."
    )
    assert schema_argument_hint({'action': 'invoke-secret'}, schema) == (
        "Argument 'action' must be one of: open, close. Correct the call using the offered tool schema."
    )
    assert schema_argument_hint({'action': 'open'}, schema) == ''


def test_public_error_projection_keeps_fixed_messages_and_redacts_execution_details():
    audited = 'The operation is outside the preview safety policy. No change was made.'
    assert public_tool_error(ValueError(audited), public_errors={audited: audited}) == audited
    assert public_tool_error(
        ValueError('private trace'), execution_attempted=True, public_errors={},
    ) == 'The tool failed unexpectedly. Check the server log and retry.'
    assert public_tool_error(
        json.JSONDecodeError('secret parse detail', 'bad-json', 1), public_errors={},
    ) == 'Tool arguments are not valid JSON. Correct the JSON object and retry.'
    assert public_tool_error(
        jsonschema.ValidationError('secret validation detail'), public_errors={},
    ) == 'Tool arguments do not match the required schema. Correct the call using the offered tool schema.'


def test_memory_tool_result_stays_row_parseable_before_observation_cap():
    from backend.agent.compact_responses import preview_tool_result_text

    rows = 'Found 323 memory entries:\n\n' + '\n'.join(
        f'- [fact] `id-{index}` — Memory {index}' for index in range(400)
    )
    output = preview_tool_result_text(
        {'results': rows, 'exit_code': 0}, 'manage_memory', {'action': 'list'},
    )
    assert output.startswith('Found 323 memory entries:')
    assert '- [fact] `id-0` — Memory 0' in output
    assert not output.startswith('{')


def test_long_skill_index_retains_readable_names_instead_of_truncated_json():
    from backend.agent.compact_responses import preview_tool_result_text
    index = '- **first-skill**: Description\n- **second-skill**: Description\n' + 'Long description ' * 800
    text = preview_tool_result_text({'results': index, 'exit_code': 0}, 'manage_skills', {'action': 'list'})
    assert text.startswith('- **first-skill**: Description\n- **second-skill**: Description\n')
    assert '[Tool result truncated' in text
    # Structured document results retain IDs and other payload fields.
    result = {'results': 'Saved', 'doc_id': 'doc-test'}
    assert json.loads(preview_tool_result_text(result, 'create_document', {})) == result
