"""Safe error projections for compact tool validation and execution."""
import json

import jsonschema


def schema_argument_hint(args, schema):
    """Describe a schema mismatch using only the offered schema and arguments."""
    if not isinstance(schema, dict):
        return ''
    try:
        validator = jsonschema.validators.validator_for(schema)(schema)
        error = jsonschema.exceptions.best_match(validator.iter_errors(args))
    except jsonschema.exceptions.SchemaError:
        return ''
    if error is None:
        return ''
    location = '.'.join(str(part) for part in error.absolute_path)[:80]
    field = f"'{location}' " if location else ''
    if error.validator == 'required' and isinstance(error.instance, dict):
        missing = [str(name) for name in error.validator_value if name not in error.instance]
        prefix = f'{location}.' if location else ''
        hint = 'Missing required argument: ' + ', '.join(f"'{prefix}{name}'" for name in missing) + '.'
    elif error.validator == 'type':
        expected = error.validator_value
        expected = ' or '.join(expected) if isinstance(expected, list) else str(expected)
        hint = f'Argument {field}must be of type {expected}.'
    elif error.validator == 'enum':
        allowed = ', '.join(str(value) for value in error.validator_value[:12])
        hint = f'Argument {field}must be one of: {allowed}.'
    elif error.validator == 'additionalProperties':
        hint = 'Remove arguments the offered tool schema does not define.'
    else:
        return ''
    return f'{hint} Correct the call using the offered tool schema.'


def public_tool_error(exc, *, execution_attempted=False, public_errors):
    """Keep useful fixed domain guidance while withholding arbitrary diagnostics."""
    if execution_attempted:
        return 'The tool failed unexpectedly. Check the server log and retry.'
    if isinstance(exc, json.JSONDecodeError):
        return 'Tool arguments are not valid JSON. Correct the JSON object and retry.'
    if isinstance(exc, jsonschema.ValidationError):
        return 'Tool arguments do not match the required schema. Correct the call using the offered tool schema.'
    detail = str(exc)
    if detail.startswith('Artifact completion Python must reference the required '):
        return 'Artifact completion Python must create non-empty output at the required artifact target.'
    if detail.startswith('Shell access to credential variable '):
        return 'Shell access to credentials is blocked. Use brokered native tools.'
    return public_errors.get(detail, 'The tool call could not be validated. Check its arguments and retry.')
