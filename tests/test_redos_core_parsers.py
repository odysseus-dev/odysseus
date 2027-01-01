"""Preserve legacy text-call/listing semantics and bound hostile scans."""

import random
import re

import pytest

from src.tool_parsing import (
    _GEMMA_TOOL_CALL_OPEN_RE,
    _GEMMA_TOOL_CALL_CLOSE_RE,
    _QWEN_FUNCTION_OPEN_RE,
    _QWEN_FUNCTION_CLOSE_RE,
    _QWEN_PARAMETER_OPEN_RE,
    _QWEN_PARAMETER_CLOSE_RE,
    _iter_named_blocks,
    _iter_qwen_python_args,
    _strip_delimited,
    parse_tool_blocks,
    strip_tool_blocks,
)

_GEMMA = re.compile(
    r"<\|?tool_call\|?>\s*call:([\w\d_-]+)\s*(\{[\s\S]*?\})\s*<\|?tool_call\|?>",
    re.I,
)
_QWEN_FUNCTION = re.compile(r"<function=([A-Za-z_][\w:.-]*)>\s*([\s\S]*?)\s*</function>")
_QWEN_PARAMETER = re.compile(r"<parameter=([A-Za-z_]\w*)>\s*([\s\S]*?)\s*</parameter>")
_QWEN_ARGS = re.compile(r"([A-Za-z_]\w*)\s*=\s*(['\"].*?['\"]|[^,]+)")


def test_gemma_delimiters_match_legacy_parse_and_strip():
    cases = [
        "ordinary prose", "<|tool_call|>call:web_search{query: 'news'}<|tool_call|>",
        "before<tool_call> call:read-file {\npath: 'README.md'\n} <tool_call>after",
        "<tool_call>call:x{a}<tool_call>call:y{b}<tool_call>",
        "<tool_call>call:x{<tool_call>call:y{b}<tool_call>",
        "<tool_call>call:x{unclosed", "}<tool_call><tool_call>call:x{unclosed",
    ]
    for text in cases:
        actual = [(name, "{" + body + "}") for name, body in _iter_named_blocks(
            text, _GEMMA_TOOL_CALL_OPEN_RE, _GEMMA_TOOL_CALL_CLOSE_RE
        )]
        assert actual == _GEMMA.findall(text)
        assert _strip_delimited(text, _GEMMA_TOOL_CALL_OPEN_RE, _GEMMA_TOOL_CALL_CLOSE_RE) == _GEMMA.sub("", text)
    raw = '<|tool_call|>call:web_search{"query":"news"}<|tool_call|>'
    assert [(b.tool_type, b.content) for b in parse_tool_blocks(raw)] == [("web_search", "news")]
    assert strip_tool_blocks(raw) == ""


@pytest.mark.parametrize("reference,opener,closer,tokens", [
    (_QWEN_FUNCTION, _QWEN_FUNCTION_OPEN_RE, _QWEN_FUNCTION_CLOSE_RE,
     ["<function=manage_notes>", "</function>", "a", "\n", "\t", " "]),
    (_QWEN_PARAMETER, _QWEN_PARAMETER_OPEN_RE, _QWEN_PARAMETER_CLOSE_RE,
     ["<parameter=query>", "</parameter>", "a", "\n", "\t", " "]),
])
def test_qwen_delimiters_preserve_names_and_stripped_values(reference, opener, closer, tokens):
    rng = random.Random(6503)
    for _ in range(1000):
        text = "".join(rng.choices(tokens, k=16))
        expected = [(name, body.strip()) for name, body in reference.findall(text)]
        actual = [(name, body.strip()) for name, body in _iter_named_blocks(text, opener, closer)]
        assert actual == expected


def test_qwen_python_arguments_preserve_permissive_legacy_grammar():
    cases = ["action='list', limit=5", "action = \"list\"", "1key=2", "aé=4",
             "key='mismatched\"", "broken word, okay=2", "a=\t, b=3", "a=\n'hi'", "a='hi\nthere'"]
    rng = random.Random(6503)
    tokens = ["key", "1", "中", "é", "=", "\n", " ", "\t", "'", '"', ",", "-", "_", "[]"]
    cases += ["".join(rng.choices(tokens, k=20)) for _ in range(2000)]
    for text in cases:
        assert list(_iter_qwen_python_args(text)) == _QWEN_ARGS.findall(text), text
