"""Genuine results of the six SYSTEM-class tools, built by the code that builds them.

Residual R6 turns on what a stored SYSTEM-tool result may contain, so the tests need results the
server really produces rather than hand-written stand-ins. ``update_plan``, ``ask_user`` and
``todowrite`` run their real implementations. The document tools and the editor screenshot need a
database or a browser bridge, so their result dicts are the exact shapes their ``return``
statements build (``src/agent_tools/document_tools.py`` and ``editor_tools.py``).

Each result is rendered the way both engines store it:

* ``primary``: ``format_tool_result``, the text the native engine records as ``native_result``.
* ``compact``: ``preview_tool_result_text``, the text the compact engine stores in ``clean_v3_turn``.
"""

import asyncio
import json
import tempfile

import src.agent_tools.coding_tools as coding_tools
from src.agent_tools.interaction_tools import AskUserTool, UpdatePlanTool
from backend.agent.compact_responses import preview_tool_result_text
from src.tool_execution import format_tool_result

SYSTEM_TOOLS = ('update_plan', 'todowrite', 'ask_user', 'create_document', 'suggest_document',
                'get_editor_screenshot')

# A real 1x1 PNG, so the image payload check sees genuine magic bytes.
PNG_DATA_URL = ('data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8'
                'z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==')
DOC_ID = '123e4567-e89b-12d3-a456-426614174000'

CALLS = {
    'update_plan': {'plan': '- [x] Draft the outline\n- [ ] Review the outline'},
    'todowrite': {'todos': [{'content': 'Write the tests', 'status': 'in_progress', 'priority': 'high'}]},
    'ask_user': {'question': 'Which format?',
                 'options': [{'label': 'PDF', 'description': 'portable'}, {'label': 'DOCX'}]},
    'create_document': {'title': 'Meeting notes', 'language': 'markdown', 'content': 'Agenda and decisions'},
    'suggest_document': {'suggestions': [{'find': 'teh', 'replace': 'the', 'reason': 'typo'}]},
    'get_editor_screenshot': {},
}


async def _real_results():
    results = {}
    coding_tools._TODO_DIR, saved = tempfile.mkdtemp(), coding_tools._TODO_DIR
    try:
        arguments = json.dumps(CALLS['update_plan'])
        results['update_plan'] = (await UpdatePlanTool().execute(arguments, {}))
        arguments = json.dumps(CALLS['ask_user'])
        results['ask_user'] = (await AskUserTool().execute(arguments, {}))
        arguments = json.dumps(CALLS['todowrite'])
        description = f"todowrite: {arguments.split(chr(10))[0][:80]}"
        results['todowrite'] = (
            description, await coding_tools.TodoWriteTool().execute(arguments, {'session_id': 'r6'}))
    finally:
        coding_tools._TODO_DIR = saved
    return results


def _built():
    results = asyncio.run(_real_results())
    arguments = json.dumps(CALLS['create_document'])
    results['create_document'] = (
        f"create_document: {arguments[:80]}",
        {'action': 'create', 'doc_id': DOC_ID, 'title': 'Meeting notes', 'language': 'markdown',
         'content': 'Agenda and decisions', 'version': 1})
    arguments = json.dumps(CALLS['suggest_document'])
    results['suggest_document'] = (
        f"suggest_document: {arguments[:80]}",
        {'action': 'suggest', 'doc_id': DOC_ID,
         'suggestions': [{'id': 'sugg-0123456789abcdef', 'find': 'teh', 'replace': 'the', 'reason': 'typo'}],
         'count': 1, 'partial': False, 'rejected': 0, 'invalid_suggestions': []})
    results['get_editor_screenshot'] = (
        'get_editor_screenshot',
        {'output': 'Captured the editor canvas.', 'screenshot': PNG_DATA_URL, 'exit_code': 0})
    return results


_RESULTS = _built()


def arguments_for(tool):
    """The call arguments as the model produced them and the engines store them."""
    return json.dumps(CALLS[tool])


def result_for(tool):
    return _RESULTS[tool][1]


def primary_text(tool):
    description, result = _RESULTS[tool]
    return format_tool_result(description, result)


def compact_text(tool):
    return preview_tool_result_text(result_for(tool), tool, CALLS[tool])
