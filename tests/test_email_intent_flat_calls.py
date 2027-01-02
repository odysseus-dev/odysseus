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
    (None, 180.0), ("", 180.0), ("45", 45.0), ("1.5", 5.0), ("300", 300.0),
    ("301", 300.0), ("0", 180.0), ("-3", 180.0), ("soon", 180.0),
    ("inf", 180.0), ("nan", 180.0), ("1e308", 300.0),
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
    timeout = seen['timeout']
    assert timeout.read == 150.0
    assert timeout.write == 150.0
    assert timeout.connect == 10.0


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



def test_clear_draft_and_revise_do_not_offer_ask_user():
    tools = [schema(name) for name in ['ask_user', 'mcp__email__draft_email']]
    for operation in ('draft', 'revise'):
        intent = parse_email_task_intent({
            'operation': operation, 'destination': 'mailbox', 'dependencies': [],
            'needs_clarification': False, 'summary': 'Thank Jon for lunch.',
        })
        offered = [item['function']['name'] for item in scope_email_tools(tools, intent)]
        assert 'ask_user' not in offered, operation


def test_read_clarification_withholds_editor_mutations():
    intent = parse_email_task_intent({
        'operation': 'read', 'dependencies': ['email'],
        'needs_clarification': True, 'summary': 'Which email?',
    })
    tools = [schema(name) for name in ['ask_user', 'mcp__email__search_emails',
                                       'manage_documents', 'edit_document',
                                       'create_document', 'update_document',
                                       'suggest_document']]
    offered = [item['function']['name'] for item in scope_email_tools(
        tools, intent, active_editor=True)]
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



def test_flat_json_examples_are_ignored_when_skip_fenced():
    fenced = 'Example:\n```json\n{"name": "manage_notes", "arguments": {"action": "list"}}\n```\nDone.'
    inline = 'Use `{"name": "manage_notes", "arguments": {"action": "list"}}` here.'
    for text in (fenced, inline):
        assert parse_tool_blocks(
            text, skip_fenced=True, additional_tool_names=['manage_notes'],
        ) == []
        assert strip_tool_blocks(
            text, skip_fenced=True, additional_tool_names=['manage_notes'],
        ) == text


def test_nested_json_containers_are_never_treated_as_tool_calls():
    text = '{"example": {"name": "manage_notes", "arguments": {"action": "list"}}}'
    assert parse_tool_blocks(
        text, additional_tool_names=['manage_notes'],
    ) == []
    assert strip_tool_blocks(
        text, additional_tool_names=['manage_notes'],
    ) == text


def test_multiple_flat_json_calls_parse_and_strip_together():
    text = (
        'First.\n'
        '{"name": "manage_notes", "arguments": {"action": "list"}}\n'
        '{"name": "manage_notes", "arguments": {"action": "search"}}\n'
        'Last.'
    )
    blocks = parse_tool_blocks(
        text, additional_tool_names=['manage_notes'],
    )
    assert [(b.tool_type, json.loads(b.content)) for b in blocks] == [
        ('manage_notes', {'action': 'list'}),
        ('manage_notes', {'action': 'search'}),
    ]
    assert strip_tool_blocks(
        text, additional_tool_names=['manage_notes'],
    ) == 'First.\nLast.'


def test_flat_json_aliases_casing_and_nonfinite_match_between_parse_and_strip():
    alias = '{"name": "search", "arguments": {"query": "news"}}'
    assert [(b.tool_type, b.content) for b in parse_tool_blocks(alias)] == [
        ('web_search', 'news'),
    ]
    assert strip_tool_blocks(alias) == ''

    upper = '{"name": "DRAFT_EMAIL", "arguments": {"to": "a@example.com"}}'
    assert [b.tool_type for b in parse_tool_blocks(upper)] == ['mcp__email__draft_email']
    assert strip_tool_blocks(upper) == ''

    nonfinite = '{"name": "web_search", "arguments": {"query": NaN}}'
    assert parse_tool_blocks(nonfinite) == []
    assert strip_tool_blocks(nonfinite) == nonfinite


def test_flat_json_prose_strip_requires_recovered_names_on_skip_fenced_routes():
    text = 'Use {"name": "manage_notes", "arguments": {"action": "list"}}.'
    assert strip_tool_blocks(text, skip_fenced=True) == text
    assert strip_tool_blocks(
        text, skip_fenced=True, additional_tool_names=['manage_notes'],
    ) == 'Use .'


def test_bracket_flood_is_fast():
    import time
    for text in ('[' * 20000, '{' * 20000, '{"name": ' * 10000):
        trimmed = text.strip()
        start = time.perf_counter()
        assert parse_tool_blocks(text) == []
        assert strip_tool_blocks(text) == trimmed
        assert time.perf_counter() - start < 4.0


def test_preview_flat_json_ask_user_replaces_streamed_json_before_question(monkeypatch):
    endpoint = "http://model.invalid/v1/chat/completions"
    executed = []

    @asynccontextmanager
    async def model(client, endpoint_url, headers, request, recovery, omit_max_tokens=False):
        content = (
            'Let me ask.\n'
            '{"name": "ask_user", "arguments": {"question": "What should I say?", '
            '"options": [{"label": "Lunch"}, {"label": "Meeting"}]}}'
        )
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
        return block.tool_type, {
            'ask_user': json.loads(block.content), 'blocked': True, 'exit_code': 0,
        }

    monkeypatch.setattr(preview, "preview_model_response", model)
    monkeypatch.setattr(preview, "execute_tool_block", execute)
    contract = resolve_turn_contract(
        capabilities={"notes"}, schemas=FUNCTION_TOOL_SCHEMAS, policy=ToolPolicy())

    async def run():
        return [chunk async for chunk in preview.stream_preview(
            endpoint_url=endpoint, model="test-model",
            messages=[{"role": "user", "content": "Show my notes"}], headers={},
            turn_contract=contract, session_id=None, owner="tester",
            disabled_tools=set(), tool_policy=None, max_rounds=4,
            context_resolution=ContextResolution(
                32768, ContextEvidence.OPERATOR_DECLARED, "test",
                endpoint_url=endpoint, model="test-model"))]

    events = [json.loads(chunk[6:]) for chunk in asyncio.run(run())
              if chunk.startswith("data: {")]
    assert executed == [("ask_user", {
        "question": "What should I say?",
        "options": [{"label": "Lunch"}, {"label": "Meeting"}],
    })]
    replacement = next(item for item in events if item.get('type') == 'final_response')
    assert replacement['content'] == 'Let me ask.'
    assert replacement['replacement_scope'] == 'turn'
    ask_event_index = next(i for i, item in enumerate(events)
                           if item.get('type') == 'ask_user')
    replacement_index = events.index(replacement)
    assert replacement_index < ask_event_index
    assert '{"name"' not in replacement['content']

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


def test_preview_does_not_recover_flat_json_when_tool_choice_none(monkeypatch):
    endpoint = "http://model.invalid/v1/chat/completions"
    executed = []
    seen_choices = []

    @asynccontextmanager
    async def model(client, endpoint_url, headers, request, recovery, omit_max_tokens=False):
        seen_choices.append(request.get("tool_choice"))
        content = (
            'Note on DSML formatting.\n'
            '{"name": "manage_notes", "arguments": {"action": "list"}}'
        )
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
        executed.append(block.tool_type)
        return block.tool_type, {"results": "- [id] **Router**", "exit_code": 0}

    monkeypatch.setattr(preview, "preview_model_response", model)
    monkeypatch.setattr(preview, "execute_tool_block", execute)
    monkeypatch.setattr(preview, "spec_direct_no_tools_p", lambda *a, **k: 0.97)
    monkeypatch.setenv("ODYSSEUS_SPEC_DIRECT_MODE", "tool_choice_none")
    contract = resolve_turn_contract(
        capabilities={"notes"}, schemas=FUNCTION_TOOL_SCHEMAS, policy=ToolPolicy())
    contract = preview.replace(contract, required=frozenset())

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
    assert seen_choices == ["none"]
    assert executed == []
    assert not any(item.get('type') == 'tool_markup_recovery' for item in events)


def test_strict_json_error_then_deep_nesting_does_not_crash():
    deep = '{"a": NaN, "b": ' + ('[' * 1500) + (']' * 1500) + '} "name" "arguments"'
    assert parse_tool_blocks(deep, skip_fenced=True, additional_tool_names=['manage_notes']) == []
    assert strip_tool_blocks(deep, skip_fenced=True, additional_tool_names=['manage_notes']) == deep


def test_code_example_masking_handles_crlf_mixed_closers_blockquotes_and_inline_fences():
    call = '{"name": "manage_notes", "arguments": {"action": "list"}}'
    crlf_then_call = f'```json\r\n{call}\r\n```\r\n{call}'
    blocks = parse_tool_blocks(crlf_then_call, skip_fenced=True, additional_tool_names=['manage_notes'])
    assert len(blocks) == 1

    mixed_closer = f'```json\n```~~~\n{call}\n```'
    assert parse_tool_blocks(mixed_closer, skip_fenced=True, additional_tool_names=['manage_notes']) == []

    quoted_fence = f'> ```json\n> {call}\n> ```'
    assert parse_tool_blocks(quoted_fence, skip_fenced=True, additional_tool_names=['manage_notes']) == []

    inline_triple = f'```foo``` note\n{call}'
    assert len(parse_tool_blocks(inline_triple, skip_fenced=True, additional_tool_names=['manage_notes'])) == 1

    double_tick_span = f'``foo``` {call} ``'
    assert parse_tool_blocks(double_tick_span, skip_fenced=True, additional_tool_names=['manage_notes']) == []


@pytest.mark.asyncio
async def test_classifier_connect_timeout_does_not_exceed_clamped_timeout(monkeypatch):
    monkeypatch.setenv("ODYSSEUS_EMAIL_INTENT_TIMEOUT", "5")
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
    assert seen['timeout'].read == 5.0
    assert seen['timeout'].connect == 5.0


def test_preview_flat_json_ask_user_without_prose_replaces_streamed_draft_via_question_delta(monkeypatch):
    endpoint = "http://model.invalid/v1/chat/completions"

    @asynccontextmanager
    async def model(client, endpoint_url, headers, request, recovery, omit_max_tokens=False):
        content = (
            '{"name": "ask_user", "arguments": {"question": "What should I say?", '
            '"options": [{"label": "Lunch"}, {"label": "Meeting"}]}}'
        )

        class Response:
            status_code = 200

            def raise_for_status(self):
                pass

            async def aiter_lines(self):
                yield "data: " + json.dumps({"choices": [{"index": 0, "delta": {"content": content}}]})
                yield "data: " + json.dumps({"choices": [{
                    "index": 0, "delta": {}, "finish_reason": "stop"}]})
                yield "data: [DONE]"

        yield Response()

    async def execute(block, *args, **kwargs):
        return block.tool_type, {
            'ask_user': json.loads(block.content), 'blocked': True, 'exit_code': 0,
        }

    monkeypatch.setattr(preview, "preview_model_response", model)
    monkeypatch.setattr(preview, "execute_tool_block", execute)
    contract = resolve_turn_contract(
        capabilities={"notes"}, schemas=FUNCTION_TOOL_SCHEMAS, policy=ToolPolicy())

    async def run():
        return [chunk async for chunk in preview.stream_preview(
            endpoint_url=endpoint, model="test-model",
            messages=[{"role": "user", "content": "Show my notes"}], headers={},
            turn_contract=contract, session_id=None, owner="tester",
            disabled_tools=set(), tool_policy=None, max_rounds=4,
            context_resolution=ContextResolution(
                32768, ContextEvidence.OPERATOR_DECLARED, "test",
                endpoint_url=endpoint, model="test-model"))]

    events = [json.loads(chunk[6:]) for chunk in asyncio.run(run())
              if chunk.startswith("data: {")]
    assert not any(item.get('type') == 'final_response' and not item.get('content') for item in events)
    question_delta = next(
        item for item in events
        if item.get('delta') == 'What should I say?'
    )
    assert question_delta.get('render_owner') == 'streamed'
    assert question_delta.get('replacement_scope') == 'turn'

    from routes.chat_routes import _AgentRenderState
    render_state = _AgentRenderState()
    for item in events:
        render_state.consume(item)
    assert render_state.content == 'What should I say?'
    assert '{"name"' not in render_state.content
    assert render_state.metadata().get('replacement_scope') == 'turn'


def test_preview_flat_json_path_does_not_execute_fenced_pattern_4e(monkeypatch):
    endpoint = "http://model.invalid/v1/chat/completions"
    executed = []

    @asynccontextmanager
    async def model(client, endpoint_url, headers, request, recovery, omit_max_tokens=False):
        content = (
            'Schema fields include "name" and "arguments".\n'
            '```python\nmanage_notes(action="list")\n```'
        )

        class Response:
            status_code = 200

            def raise_for_status(self):
                pass

            async def aiter_lines(self):
                yield "data: " + json.dumps({"choices": [{"index": 0, "delta": {"content": content}}]})
                yield "data: " + json.dumps({"choices": [{
                    "index": 0, "delta": {}, "finish_reason": "stop"}]})
                yield "data: [DONE]"

        yield Response()

    async def execute(block, *args, **kwargs):
        executed.append(block.tool_type)
        return block.tool_type, {"results": "ok", "exit_code": 0}

    monkeypatch.setattr(preview, "preview_model_response", model)
    monkeypatch.setattr(preview, "execute_tool_block", execute)
    contract = resolve_turn_contract(
        capabilities={"notes"}, schemas=FUNCTION_TOOL_SCHEMAS, policy=ToolPolicy())

    async def run():
        return [chunk async for chunk in preview.stream_preview(
            endpoint_url=endpoint, model="Ajax",
            messages=[{"role": "user", "content": "Show schema fields"}], headers={},
            turn_contract=contract, session_id=None, owner="tester",
            disabled_tools=set(), tool_policy=None, max_rounds=4,
            context_resolution=ContextResolution(
                32768, ContextEvidence.OPERATOR_DECLARED, "test",
                endpoint_url=endpoint, model="Ajax"))]

    asyncio.run(run())
    assert executed == []


def test_preview_dsml_still_strips_when_no_tools_on_wire(monkeypatch):
    endpoint = "http://model.invalid/v1/chat/completions"
    executed = []
    rounds = []

    @asynccontextmanager
    async def model(client, endpoint_url, headers, request, recovery, omit_max_tokens=False):
        rounds.append(len(request.get("tools") or []))
        content = (
            'Here is the result.\n'
            '<｜DSML｜function_calls><｜DSML｜invoke name="manage_notes">'
            '<｜DSML｜parameter name="action" string="true">list</｜DSML｜parameter>'
            '</｜DSML｜invoke></｜DSML｜function_calls>'
        ) if len(rounds) == 1 else 'Plain final answer.'

        class Response:
            status_code = 200

            def raise_for_status(self):
                pass

            async def aiter_lines(self):
                yield "data: " + json.dumps({"choices": [{"index": 0, "delta": {"content": content}}]})
                yield "data: " + json.dumps({"choices": [{
                    "index": 0, "delta": {}, "finish_reason": "stop"}]})
                yield "data: [DONE]"

        yield Response()

    async def execute(block, *args, **kwargs):
        executed.append(block.tool_type)
        return block.tool_type, {"results": "ok", "exit_code": 0}

    monkeypatch.setattr(preview, "preview_model_response", model)
    monkeypatch.setattr(preview, "execute_tool_block", execute)
    contract = resolve_turn_contract(capabilities=set(), schemas=[], policy=ToolPolicy())

    async def run():
        return [chunk async for chunk in preview.stream_preview(
            endpoint_url=endpoint, model="test-model",
            messages=[{"role": "user", "content": "answer directly"}], headers={},
            turn_contract=contract, session_id=None, owner="tester",
            disabled_tools=set(), tool_policy=None, max_rounds=3,
            context_resolution=ContextResolution(
                32768, ContextEvidence.OPERATOR_DECLARED, "test",
                endpoint_url=endpoint, model="test-model"))]

    events = [json.loads(chunk[6:]) for chunk in asyncio.run(run())
              if chunk.startswith("data: {")]
    finals = [item["content"] for item in events if item.get("type") == "final_response"]
    assert executed == []
    assert finals and "DSML" not in finals[-1]


def test_flat_json_after_malformed_json_on_same_line_is_still_recovered():
    text = '{"bad": x} {"name": "ask_user", "arguments": {"q": 1}}'
    blocks = parse_tool_blocks(text, additional_tool_names=['ask_user'])
    assert [(b.tool_type, json.loads(b.content)) for b in blocks] == [
        ('ask_user', {'q': 1}),
    ]
    assert strip_tool_blocks(text, additional_tool_names=['ask_user']) == '{"bad": x}'
