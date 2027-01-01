"""Compact-engine terminal response and list projection helpers."""

from __future__ import annotations

import json

from src.tool_utils import clip_middle
from backend.agent.compact_editor import editor_batch_continues
from backend.agent.compact_tool_surface import canonical


def bounded_search_observation(output, budget=8000):
    from src.search_passages import bounded_search_observation as compact
    return compact(output, budget)


#: Tools whose output is a log: the reason for a failure is at its end.
COMMAND_TOOLS = frozenset({'bash', 'python', 'host_shell', 'manage_bg_jobs'})


def _command_observation(output, budget=8000):
    """Fit a command's result in the budget without losing the end of its output."""
    if isinstance(output, str):
        return clip_middle(output, budget)
    texts = [key for key in ('output', 'stdout', 'stderr', 'error') if isinstance(output.get(key), str)]
    room = budget
    while True:
        # Encoding makes text longer by an amount that depends on the text, so
        # shorten the output until the whole record fits.
        encoded = json.dumps({**output, **{key: clip_middle(output[key], room) for key in texts}},
                             ensure_ascii=False)
        if len(encoded) <= budget or room < 200:
            return encoded
        room = min(room - 100, room * budget // len(encoded))


def preview_tool_result_text(result, tool, args):
    """Preserve failure evidence before applying the observation budget."""
    if result.get('settlement_message'):
        return str(result['settlement_message'])[:8000]
    if canonical(tool) == 'private_browser':
        from src.browser_observation import compact_browser_observation
        return compact_browser_observation(result)
    output = result.get('output') or result.get('error') or result
    if canonical(tool) == 'edit_document' and result.get('doc_id') and not result.get('error'):
        output = {
            'action': 'edit', 'title': result.get('title'), 'applied': result.get('applied', 0),
            'skipped': result.get('skipped', 0), 'version': result.get('version'),
            'partial': bool(result.get('partial')),
        }
        saved_content = result.get('content')
        if not result.get('partial') and isinstance(saved_content, str) and len(saved_content) <= 4000:
            output['current_content'] = saved_content
            output['content_state'] = 'Saved source after these edits; earlier FIND text may no longer exist.'
        if result.get('partial'):
            output.update({
                'rejected': result['rejected'], 'invalid_edits': result['invalid_edits'],
                'instruction': 'The valid edits are already saved. Retry only the rejected FIND '
                               'entries with exact unique source text from the refreshed active '
                               'document. Do not resend successful entries or claim completion yet.',
            })
        elif editor_batch_continues('edit_document', args):
            output['instruction'] = 'This batch is saved. Continue with the next unaffected passages.'
    elif canonical(tool) == 'suggest_document' and result.get('doc_id') and not result.get('error'):
        output = {
            'action': 'suggest', 'count': result.get('count', 0),
            'finds': [item.get('find') for item in result.get('suggestions', [])],
            'partial': bool(result.get('partial')),
            'invalid_suggestions': result.get('invalid_suggestions', []),
            'instruction': 'Valid suggestions are already queued for review. Continue with '
                           'different affected passages, and repair only rejected FINDs.'
                           if result.get('partial') or editor_batch_continues(tool, args) else
                           'Suggestions are queued for review.',
        }
    if (canonical(tool) in {'manage_calendar', 'manage_tasks'} and isinstance(result.get('response'), str) and not result.get('output')
            and ('events' in result or result.get('dtstart'))):
        from src.tools.calendar import calendar_result_for_model
        output = calendar_result_for_model(result)
    if result.get('error') or result.get('exit_code') not in (None, 0):
        # A nonempty stdout is not proof of success. This text is also the
        # model's saved tool message; SSE-only status cannot inform follow-ups.
        # Put the status first so a long output cannot truncate it away.
        output = {'exit_code': result.get('exit_code', 1), 'error': result.get('error'), **result}
    elif (canonical(tool) == 'manage_skills' and args.get('action') in {'list', 'index'}
            and not result.get('error') and not result.get('output')
            and isinstance(result.get('results'), str)):
        output = result['results']
    elif canonical(tool) == 'manage_tasks' and 'task_rows' in result and output is result:
        # Keep the existing bounded model observation; the terminal renderer
        # consumes the structured rows directly, without JSON truncation.
        output = {key: value for key, value in result.items() if key != 'task_rows'}
    elif (
        canonical(tool) == 'manage_memory'
        and str(args.get('action') or '').replace('-', '_').casefold() in {'list', 'index'}
        and not result.get('error')
        and isinstance(result.get('results'), str)
    ):
        # Keep the row-oriented payload parseable. JSON-encoding hundreds of
        # entries before the observation cap can cut inside a quoted string,
        # leaving neither the model nor canonical renderer usable evidence.
        output = result['results']
    if canonical(tool) in COMMAND_TOOLS:
        output = _command_observation(output)
    output = output if isinstance(output, str) else json.dumps(output, ensure_ascii=False)
    if canonical(tool) == 'web_search' and not result.get('error') and result.get('exit_code') in (None, 0):
        output = bounded_search_observation(output)
    if len(output) > 8000:
        output = output[:8000] + '\n[Tool result truncated at 8000 characters.]'
    return output
