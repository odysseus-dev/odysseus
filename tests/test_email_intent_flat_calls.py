"""Local-model email scope: slow classifier timeout, clarification scope, flat JSON calls."""
import asyncio
import json
from contextlib import asynccontextmanager

import pytest

import src.agent_tools  # noqa: F401  (break agent_tools<->tool_parsing import cycle)
from src import clean_agent_preview as preview
from src.agent_runtime.context_resolution import ContextEvidence, ContextResolution
from src.email_task_intent import (
    classify_email_task,
    email_intent_timeout_seconds,
    parse_email_task_intent,
    scope_email_tools,
)
from src.tool_parsing import parse_tool_blocks, strip_tool_blocks
from src.tool_policy import ToolPolicy
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
from src.turn_contract import resolve_turn_contract


def schema(name):
    return {'type': 'function', 'function': {'name': name}}


@pytest.mark.parametrize("raw, expected", [
    (None, 180.0), ("", 180.0), ("45", 45.0), ("1.5", 1.5), ("0", 180.0),
    ("-3", 180.0), ("soon", 180.0),
])
def test_email_intent_timeout_is_configurable(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("ODYSSEUS_EMAIL_INTENT_TIMEOUT", raising=False)
    else:
        monkeypatch.setenv("ODYSSEUS_EMAIL_INTENT_TIMEOUT", raw)
    assert email_intent_timeout_seconds() == expected


@pytest.mark.asyncio
async def test_classifier_uses_the_configured_timeout(monkeypatch):
    monkeypatch.setenv("ODYSSEUS_EMAIL_INTENT_TIMEOUT", "150")
    seen = {}

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {'choices': [{'message': {'content': json.dumps({
                'operation': 'draft', 'dependencies': [], 'summary': 'Thank Jon'})}}]}

    class Client:
        async def post(self, *args, **kwargs):
            seen['timeout'] = kwargs['timeout']
            return Response()

    await classify_email_task(Client(), endpoint_url='http://fixture', headers={},
                              model='Ajax', history=[{'role': 'user', 'content': 'Draft an email to Jon.'}])
    assert seen['timeout'] == 150.0


def test_clarification_withholds_draft_and_send_tools():
    intent = parse_email_task_intent({
        'operation': 'draft', 'destination': 'mailbox', 'dependencies': ['email'],
        'needs_clarification': True, 'summary': 'Draft an email to Jon.',
    })
    tools = [schema(name) for name in [
        'ask_user', 'mcp__email__read_email', 'mcp__email__search_emails',
        'mcp__email__draft_email', 'mcp__email__draft_email_reply',
        'mcp__email__send_email', 'mcp__email__reply_to_email',
        'resolve_contact', 'web_fetch',
    ]]
    offered = [item['function']['name'] for item in scope_email_tools(tools, intent)]
    assert offered == ['ask_user', 'mcp__email__read_email', 'mcp__email__search_emails']


def test_clarification_without_dependencies_only_offers_ask_user():
    intent = parse_email_task_intent({
        'operation': 'draft', 'destination': 'mailbox', 'dependencies': [],
        'needs_clarification': True, 'summary': 'Draft an email to Jon.',
    })
    tools = [schema(name) for name in [
        'ask_user', 'mcp__email__draft_email', 'mcp__email__send_email', 'web_fetch',
    ]]
    assert [item['function']['name'] for item in scope_email_tools(tools, intent)] == ['ask_user']


def test_read_clarification_keeps_read_dependencies_and_ask_user():
    intent = parse_email_task_intent({
        'operation': 'read', 'dependencies': ['email'],
        'needs_clarification': True, 'summary': 'Which email?',
    })
    tools = [schema(name) for name in [
        'ask_user', 'mcp__email__search_emails', 'mcp__email__draft_email', 'web_fetch',
    ]]
    offered = [item['function']['name'] for item in scope_email_tools(tools, intent)]
    assert offered == ['ask_user', 'mcp__email__search_emails']


def test_flat_json_envelope_for_declared_tool_parses_and_strips():
    raw = (
        'I will ask for the missing detail.\n'
        '{"name": "ask_user", "arguments": {"question": "What should I say?", '
        '"options": ["Lunch", "Meeting"]}}\nDone.'
    )
    blocks = parse_tool_blocks(raw, skip_fenced=True, additional_tool_names=['ask_user'])
    assert [(b.tool_type, json.loads(b.content)) for b in blocks] == [
        ('ask_user', {'question': 'What should I say?', 'options': ['Lunch', 'Meeting']})
    ]
    cleaned = strip_tool_blocks(raw, skip_fenced=True, additional_tool_names=['ask_user'])
    assert cleaned == 'I will ask for the missing detail.\nDone.'


def test_flat_json_envelope_for_known_email_and_mcp_tools():
    for name, tool_type in [
        ('draft_email', 'mcp__email__draft_email'),
        ('mcp__email__list_emails', 'mcp__email__list_emails'),
    ]:
        raw = json.dumps({'name': name, 'arguments': {'to': 'jon@example.com'}})
        blocks = parse_tool_blocks(raw)
        assert [(b.tool_type, json.loads(b.content)) for b in blocks] == [
            (tool_type, {'to': 'jon@example.com'})
        ]
        assert strip_tool_blocks(raw) == ''


def test_unknown_or_malformed_flat_json_is_left_as_prose():
    for raw in [
        '{"name": "not_a_tool", "arguments": {"x": 1}}',
        '{"name": "ask_user", "arguments": "not an object"}',
        '{"name": "ask_user", "arguments": {}, "extra": 1}',
    ]:
        assert parse_tool_blocks(raw, additional_tool_names=['ask_user']) == []
        assert strip_tool_blocks(raw, additional_tool_names=['ask_user']) == raw


def test_raw_openai_function_shape_still_parses():
    raw = (
        '{"function":{"arguments":"{\\"action\\":\\"add\\",\\"text\\":\\"x\\"}",'
        '"name":"manage_memory"},"id":"call_1","type":"function"}'
    )
    blocks = parse_tool_blocks(raw)
    assert [(b.tool_type, b.content) for b in blocks] == [('manage_memory', 'add\nx')]
    assert strip_tool_blocks(raw) == ''


def test_preview_recovers_flat_json_tool_call_and_hides_prose_payload(monkeypatch):
    endpoint = "http://model.invalid/v1/chat/completions"
    requests, executed = [], []

    @asynccontextmanager
    async def model(client, endpoint_url, headers, request, recovery, omit_max_tokens=False):
        requests.append(request)
        content = (
            'Let me list them.\n'
            '{"name": "manage_notes", "arguments": {"action": "list"}}'
        ) if len(requests) == 1 else 'MODEL ANSWER'
        delta = {"content": content}

        class Response:
            status_code = 200

            def raise_for_status(self):
                pass

            async def aiter_lines(self):
                yield "data: " + json.dumps({"choices": [{"index": 0, "delta": delta}]})
                yield "data: " + json.dumps({"choices": [{
                    "index": 0, "delta": {}, "finish_reason": "stop"}]})
                yield "data: [DONE]"

        yield Response()

    async def execute(block, *args, **kwargs):
        executed.append((block.tool_type, json.loads(block.content)))
        return block.tool_type, {"results": "- [id] **Router**", "exit_code": 0}

    monkeypatch.setattr(preview, "preview_model_response", model)
    monkeypatch.setattr(preview, "execute_tool_block", execute)
    contract = resolve_turn_contract(
        capabilities={"notes"}, schemas=FUNCTION_TOOL_SCHEMAS, policy=ToolPolicy())

    async def run():
        return [chunk async for chunk in preview.stream_preview(
            endpoint_url=endpoint, model="Ajax",
            messages=[{"role": "user", "content": "Show my notes"}], headers={},
            turn_contract=contract, session_id=None, owner="tester",
            disabled_tools=set(), tool_policy=None, max_rounds=4,
            context_resolution=ContextResolution(
                32768, ContextEvidence.OPERATOR_DECLARED, "test",
                endpoint_url=endpoint, model="Ajax"))]

    events = [json.loads(chunk[6:]) for chunk in asyncio.run(run())
              if chunk.startswith("data: {")]
    assert executed == [("manage_notes", {"action": "list"})]
    assert any(item.get('type') == 'tool_markup_recovery'
               and item.get('format') == 'flat_json' for item in events)
    assert any(item.get('type') == 'tool_output'
               and item.get('tool') == 'manage_notes' for item in events)
