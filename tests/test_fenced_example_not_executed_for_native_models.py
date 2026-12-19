"""Illustrative code fences stay inert and supported markup can be rendered."""

import json

import pytest

from src.tool_parsing import parse_tool_blocks, strip_tool_blocks
from tests.approval_security_helpers import security_admin
from tests.test_canonical_execution_candidate import frames, request, run, script
from tests.test_canonical_external_context_gate import _offer


@pytest.mark.parametrize('entry', ['main', 'wrapped'])
async def test_an_illustrative_shell_fence_never_dispatches(monkeypatch, security_admin, entry):
    from src import tool_execution

    async def unexpected_dispatch(*args, **kwargs):
        pytest.fail('A code example reached the execution backend')

    monkeypatch.setattr(tool_execution, '_execute_tool_block_impl', unexpected_dispatch)
    answer = "Use this command:\n\n```bash\nprintf example\n```"
    script(monkeypatch, [frames(answer=answer)])
    options = _offer(request(security_admin, entry), 'bash')
    options['messages'] = [{'role': 'user', 'content': 'Show an example shell command.'}]
    chunks, events = await run(options, entry)

    assert not any(event.get('type') in {'tool_start', 'tool_output'} for event in events)
    assert 'printf example' in ''.join(chunks)


def test_skip_fenced_still_recovers_xml_invoke_markup():
    leaked = (
        "Sure, I'll look that up.\n"
        '<invoke name="web_search"><parameter name="query">latest python release</parameter></invoke>'
    )
    blocks = parse_tool_blocks(leaked, skip_fenced=True)
    assert len(blocks) == 1
    assert blocks[0].tool_type == "web_search"
    assert "latest python release" in blocks[0].content


def test_stepfun_native_tool_tokens_are_executed_even_when_fenced_fallback_is_skipped():
    leaked = (
        "<｜tool▁calls▁begin｜>"
        "<｜tool▁call▁begin｜>web_search<｜tool▁sep｜>"
        '{"query":"Sweden news today"}'
        "<｜tool▁call▁end｜>"
        "<｜tool▁calls▁end｜>"
    )
    blocks = parse_tool_blocks(leaked, skip_fenced=True)
    assert len(blocks) == 1
    assert blocks[0].tool_type == "web_search"
    assert "Sweden news today" in blocks[0].content
    assert strip_tool_blocks(leaked, skip_fenced=True) == ""


def test_stepfun_native_tool_tokens_accept_plain_web_query():
    leaked = (
        "<｜tool▁call▁begin｜>web_search<｜tool▁sep｜>"
        "Sweden news today"
        "<｜tool▁call▁end｜>"
    )
    blocks = parse_tool_blocks(leaked, skip_fenced=True)
    assert len(blocks) == 1
    assert blocks[0].tool_type == "web_search"
    assert "Sweden news today" in blocks[0].content


def test_skip_fenced_still_recovers_direct_xml_tool_markup():
    leaked = (
        "I'll search now.\n"
        "<tool_call><web_search>News in Sweden today 2026-06-22</web_search></tool_call>"
    )
    blocks = parse_tool_blocks(leaked, skip_fenced=True)
    assert len(blocks) == 1
    assert blocks[0].tool_type == "web_search"
    assert "News in Sweden today 2026-06-22" in blocks[0].content
    assert strip_tool_blocks(leaked, skip_fenced=True) == "I'll search now."


def test_skip_fenced_recovers_direct_xml_tool_markup_with_unclosed_wrapper():
    leaked = (
        "I'll search now.\n"
        "<tool_call>\n"
        "<web_search>\n"
        "Sweden news today 2026-06-22\n"
        "</web_search>"
    )
    blocks = parse_tool_blocks(leaked, skip_fenced=True)
    assert len(blocks) == 1
    assert blocks[0].tool_type == "web_search"
    assert "Sweden news today 2026-06-22" in blocks[0].content
    assert strip_tool_blocks(leaked, skip_fenced=True) == "I'll search now."


def test_skip_fenced_still_recovers_dsml_markup():
    dsml = (
        "Let me search for that.\n"
        "<｜｜DSML｜｜tool_calls>"
        '<｜｜DSML｜｜invoke name="web_search">'
        '<｜｜DSML｜｜parameter name="query" string="true">latest python release</｜｜DSML｜｜parameter>'
        "</｜｜DSML｜｜invoke>"
        "</｜｜DSML｜｜tool_calls>"
    )
    blocks = parse_tool_blocks(dsml, skip_fenced=True)
    assert len(blocks) == 1
    assert blocks[0].tool_type == "web_search"
    assert "latest python release" in blocks[0].content


def test_short_dsml_calls_wrapper_is_parsed_and_fully_stripped():
    dsml = (
        "Evidence gathered.\n"
        "<｜｜DSML｜｜ calls>"
        '<｜｜DSML｜｜ invoke name="extract_text">'
        '<｜｜DSML｜｜ parameter name="path" string="true">/workspace/frame.png'
        '</｜｜DSML｜｜ parameter>'
        "</｜｜DSML｜｜ invoke>"
        "</｜｜DSML｜｜ calls>"
    )
    blocks = parse_tool_blocks(dsml, skip_fenced=True, additional_tool_names=["extract_text"])
    assert len(blocks) == 1
    assert blocks[0].tool_type == "extract_text"
    assert json.loads(blocks[0].content) == {"path": "/workspace/frame.png"}
    assert strip_tool_blocks(dsml, skip_fenced=True) == "Evidence gathered."


def test_skip_fenced_ignores_only_the_fenced_pattern():
    text = "```bash\nnpm run plan:articles\n```"
    assert parse_tool_blocks(text, skip_fenced=True) == []
    assert len(parse_tool_blocks(text, skip_fenced=False)) == 1


def test_strip_tool_blocks_preserves_fence_when_skip_fenced():
    text = "Here's an example:\n\n```bash\nnpm run plan:articles\n```\n\nJust copy that."
    cleaned = strip_tool_blocks(text, skip_fenced=True)
    assert "```bash" in cleaned
    assert "npm run plan:articles" in cleaned


def test_strip_tool_blocks_still_strips_fence_by_default():
    text = "Here's an example:\n\n```bash\nnpm run plan:articles\n```\n\nJust copy that."
    cleaned = strip_tool_blocks(text, skip_fenced=False)
    assert "```bash" not in cleaned
    assert "npm run plan:articles" not in cleaned


def test_strip_tool_blocks_always_strips_invoke_and_dsml_regardless_of_skip_fenced():
    leaked = (
        "Searching now.\n"
        '<invoke name="web_search"><parameter name="query">q</parameter></invoke>'
        "\nDone."
    )
    for skip in (True, False):
        cleaned = strip_tool_blocks(leaked, skip_fenced=skip)
        assert "<invoke" not in cleaned
        assert "Searching now." in cleaned
        assert "Done." in cleaned
