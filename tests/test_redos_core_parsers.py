"""Preserve legacy text-call/listing semantics and bound hostile scans."""

import itertools
import random
import re
import subprocess
import sys
import textwrap

import pytest

from backend.agent.compact_responses import _page_listing_request
from src.text_scanning import (
    contains_search_engine_navigation,
    iter_angle_contents,
    iter_markdown_links,
    replace_markdown_links_with_labels,
)
from src.turn_contract import (
    _WARM_RECALL,
    _WARM_RECALL_WITH_FOLLOWUP,
    _is_pure_action_prohibition,
    _mentions_under_budget,
    _strip_cancelled_request_lead,
    _strip_terminal_but,
    _terminal_clause_match,
    _warm_recall_parts,
)
from src.tool_parsing import (
    _GEMMA_TOOL_CALL_OPEN_RE,
    _GEMMA_TOOL_CALL_CLOSE_RE,
    _QWEN_FUNCTION_OPEN_RE,
    _QWEN_FUNCTION_CLOSE_RE,
    _QWEN_PARAMETER_OPEN_RE,
    _QWEN_PARAMETER_CLOSE_RE,
    _iter_named_blocks,
    _iter_qwen_python_args,
    _match_qwen_python_call,
    _parse_qwen3_native_text_call,
    _strip_delimited,
    parse_tool_blocks,
    strip_tool_blocks,
    strip_angle_tags,
    iter_email_addresses,
)

_SESSION_LINK = re.compile(r"(\[(?:\\.|[^\]])+\]\(#session-[^)]+\))")
_GEMMA = re.compile(
    r"<\|?tool_call\|?>\s*call:([\w\d_-]+)\s*(\{[\s\S]*?\})\s*<\|?tool_call\|?>",
    re.I,
)
_QWEN_FUNCTION = re.compile(r"<function=([A-Za-z_][\w:.-]*)>\s*([\s\S]*?)\s*</function>")
_QWEN_PARAMETER = re.compile(r"<parameter=([A-Za-z_]\w*)>\s*([\s\S]*?)\s*</parameter>")
_QWEN_PYTHON_CALL = re.compile(r"\b([A-Za-z_][\w:.-]*)\s*\(([^()]*)\)")
_QWEN_ARGS = re.compile(r"([A-Za-z_]\w*)\s*=\s*(['\"].*?['\"]|[^,]+)")
_WORKSPACE_SCRIPT = re.compile(
    r"/workspace/[^\s`\"']+\.(?:py|pyw|sh|bash|js|mjs|ts|rb|pl)\b", re.I
)
_PDF_URL = re.compile(r"https?://\S+(?:\.pdf\b|/pdf/)", re.I)
_WORKSPACE_ARTIFACT = re.compile(
    r"(?:file://)?/workspace/[^\s`\"']+\.(?:csv|html?|json|md|svg|txt)\b", re.I
)
_WORKSPACE_OUTPUT = re.compile(
    r"(?:file://)?/workspace/(?!input/)[^\s`\"']+\."
    r"(?:csv|html?|json|md|svg|txt|avif|bmp|gif|jpe?g|png|webp|pdf|mp4|webm)\b",
    re.I,
)
_SEARCH_ENGINE_URL = re.compile(
    r"https?://(?:[^/]+\.)?(?:google\.[^/]+|bing\.com|duckduckgo\.com)"
    r"/(?:search|sorry|html|lite|\?)",
    re.I,
)
_LEAKED_TOOL_TEXT = re.compile(
    r"(<\s*/?\s*(?:function|parameter|tool_call)\b|(?:^|\n)\s*(?:function|parameter)\s*="
    r"|\bmanage_(?:notes|calendar|memory|documents|contact)\s*\(|\"function\"\s*:\s*\"(?:manage_|mcp__)"
    r"|mcp__email__|(?:^|\n)\s*(?:web_search|web_fetch|private_browser)\s*:)", re.I,
)
_VIDEO_DETAIL_BASE = re.compile(
    r"\b(?:how\s+many|count|break\s*points?|timestamps?|what\s+time|"
    r"when\s+.*(?:end|happen)|score(?:board)?s?)\b", re.I,
)
_VIDEO_DETAIL_EXTENDED = re.compile(
    r"\b(?:how\s+many|count|sequence|in\s+order|chronological|timestamps?|"
    r"what\s+time|at\s+what\s+time|when\s+.*(?:end|happen)|"
    r"first\s+.*(?:save|attempt|event)|score(?:board)?s?)\b|"
    r"(?:多少|几次|何时|什么时候|时间|顺序)", re.I,
)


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


def test_qwen_python_call_preserves_legacy_boundary_and_nested_semantics():
    cases = [
        'manage_notes(action="list")',
        '1.web_search(query="rust")',
        '000manage_notes(action="list")',
        '9a.manage_notes(action="list")',
        'mcp__srv__tool.name:sub-op(a=1)',
        'outer(manage_notes(action="list"))',
        'prose before\nmanage_notes  ( action="list" )\nafter',
        'a.b.c-d:e',
    ]
    rng = random.Random(7027)
    tokens = ["a", "b", "0", "9", "_", ".", ":", "-", "(", ")", " ", "\t", "\n", "manage_notes", "action='list'"]
    cases += ["".join(rng.choices(tokens, k=20)) for _ in range(5000)]
    for text in cases:
        match = _QWEN_PYTHON_CALL.search(text)
        expected = match.groups() if match else None
        assert _match_qwen_python_call(text) == expected, text
    block = _parse_qwen3_native_text_call('1.manage_notes(action="list")')
    assert block is not None and block.tool_type == "manage_notes"
    assert _parse_qwen3_native_text_call('000manage_notes(action="list")') is None


def test_qwen_python_arguments_preserve_permissive_legacy_grammar():
    cases = ["action='list', limit=5", "action = \"list\"", "1key=2", "aé=4",
             "key='mismatched\"", "broken word, okay=2", "a=\t, b=3", "a=\n'hi'", "a='hi\nthere'"]
    rng = random.Random(6503)
    tokens = ["key", "1", "中", "é", "=", "\n", " ", "\t", "'", '"', ",", "-", "_", "[]"]
    cases += ["".join(rng.choices(tokens, k=20)) for _ in range(2000)]
    for text in cases:
        assert list(_iter_qwen_python_args(text)) == _QWEN_ARGS.findall(text), text


@pytest.mark.parametrize("allow_empty", [False, True])
@pytest.mark.parametrize("replacement", ["", " "])
def test_angle_tag_cleanup_matches_legacy_flat_grammar(allow_empty, replacement):
    pattern = re.compile(r"<[^>]*>" if allow_empty else r"<[^>]+>")
    cases = ["before<b>bold</b>after", "<>", "<<>>", "a<x\ny>b", "<broken",
             "<a><b>one</b></a>", "a > b", "<x title='>'>tail"]
    cases += ["".join(parts) for n in range(6)
              for parts in itertools.product("a<>\n", repeat=n)]
    for text in cases:
        assert strip_angle_tags(text, replacement, allow_empty=allow_empty) == pattern.sub(replacement, text)


@pytest.mark.parametrize("ascii_only", [False, True])
def test_email_scanner_preserves_legacy_address_sets(ascii_only):
    pattern = re.compile(
        r"[A-Za-z0-9.!#$%&\x27*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
        if ascii_only else r"[\w.+-]+@[\w.-]+\.\w+"
    )
    cases = ["a@b.example", "a+b@b.example, c@d.example", "a@b@c.example",
             "a@b.c+d@e.f", "你好@例子.中国", "a@b.-.com", "'a'@example.com",
             "a@b.x", "a@.com", "a@b...", "a@b.c@d.example"]
    rng = random.Random(6503)
    tokens = ["a", "b", "é", "中", "@", ".", "-", "+", " ", "_", "'", "!", "/"]
    cases += ["".join(rng.choices(tokens, k=30)) for _ in range(3000)]
    for text in cases:
        assert list(iter_email_addresses(text, ascii_only=ascii_only)) == pattern.findall(text), text


@pytest.mark.parametrize("prefix,target_pattern", [
    ("#session-", r"[^)]+"),
    ("#note-", r"[^)]+"),
    ("#event-", r"[0-9a-fA-F-]{8,64}"),
    ("", r"[^)]+"),
])
def test_forward_markdown_and_angle_scanners_match_legacy(prefix, target_pattern):
    reference = re.compile(r"\[([^\]]+)\]\(" + re.escape(prefix) + "(" + target_pattern + r")\)")
    validator = None if target_pattern == r"[^)]+" else re.compile(target_pattern)
    cases = ["[title](#session-id)", "[[title](#session-id)", "[](x)",
             "[a](x)[b](y)", "[a](#event-12345678)", "[a](broken"]
    rng = random.Random(6503)
    tokens = ["[", "]", "(", ")", "#session-", "#note-", "#event-", "a", "1", "-", " "]
    cases += ["".join(rng.choices(tokens, k=28)) for _ in range(3000)]
    for text in cases:
        expected = reference.findall(text)
        actual = [(label, target) for _start, _end, label, target in iter_markdown_links(
            text, target_prefix=prefix, target_re=validator
        )]
        assert actual == expected, text

    generic = re.compile(r"\[([^\]]+)\]\([^)]+\)")
    for text in cases:
        assert replace_markdown_links_with_labels(text) == generic.sub(r"\1", text), text

    angle = re.compile(r"<([^>]+)>")
    for text in cases + ["<x>", "<<x>", "<>", "<a><b>", "<<<"]:
        assert [content for _start, _end, content in iter_angle_contents(text)] == angle.findall(text)


def test_repeated_listing_words_preserve_legacy_request_grammar():
    legacy = re.compile(
        r"\s*(?:top|latest|recent|list(?: the)?|show(?: me)?(?: the)?)\s+"
        r"(?:[\w .:/-]+\s+)?(?:stories|articles|posts|headlines|pages)"
        r"(?:\s+on\s+[\w .:/-]+)?[.!?]?\s*", re.I,
    )
    for text in ("top Straße stories", "top İ stories", "lİst stories", "top storİes",
                 "top café stories", "top stories on Straße", "top stories on İ"):
        assert _page_listing_request(text) == bool(legacy.fullmatch(text)), text
    for word in ("stories", "articles", "posts", "headlines", "pages"):
        for count in (1, 2, 8, 32):
            for suffix in ("X", "@", "\tX", "on x", "on \t", "on  ", "\n"):
                for separator in (" ", " on ", "\t", " \t"):
                    text = "top " + (word + separator) * count + suffix
                    assert _page_listing_request(text) == bool(legacy.fullmatch(text)), text


def test_repeated_navigation_schemes_preserve_legacy_url_search():
    for count in (1, 2, 8, 32):
        for suffix in ("X", "google.com/search", "bing.com/html", "duckduckgo.com/?q=x"):
            text = "http://" * count + suffix
            assert contains_search_engine_navigation(text) == bool(_SEARCH_ENGINE_URL.search(text)), text


def test_turn_contract_scans_match_legacy_grammars():
    cancelled = re.compile(
        r"^(?:never\s*mind|scratch\s+that)\s*[,;:—–-]?\s*(?=(?:open|show|list|read|search|find|check|switch|go)\b)",
        re.I,
    )
    prohibition = re.compile(
        r"^\s*(?:read[- ]only(?:\s+and)?\s+)?(?:do\s+not|don['’]?t|never)\s+"
        r"(?:add|create|make|write|draft|edit|change|update|delete|remove|send|reply|run|execute|download|serve|open|save|schedule|transcribe|inspect)\b"
        r"[^.;\n]*[.!?]*\s*$", re.I,
    )
    budget = re.compile(r"\bunder\s+[¥$€£]?\s*\d+(?:[.,]\d+)?(?:\s*yen)?\b", re.I)
    terminal_specs = [
        r"[,.;?]\s*(?:(?:only|just)\s+)?(?:(?:list|show)\s+(?:me\s+)?)?a\s+few(?:\s+(?:task\s+)?(?:names?|items?|results?|entries?))?(?:\s+and\s+(?:whether|if)\s+[^.;\n]+)?",
        r"[.;]\s*read[- ]only(?:\s+(?:please|pls|plz))?\s*,?\s*(?:(?:and\s+)?(?:do\s+not|don['’]?t|dont)\s+(?:change|edit|modify)(?:\s+or\s+send)?\s+(?:anything|data))?",
        r"(?:(?:[,;]\s*(?:and\s+)?|\s+and\s+))?(?:do\s+not|don['’]?t|dont)\s+(?:touch|change|edit|modify)(?:\s+(?:anything|data|them))?(?:\s+yet)?",
        r"(?:(?:[,;]\s*(?:and\s+)?|\s+and\s+))?no\s+changes?",
        r"[,;]\s*(?:keep\s+(?:them|it)\s+)?short\s+lines?\s*,?",
    ]
    rng = random.Random(6507)
    tokens = ["never", " mind", "scratch", " that", "open", "do not", " touch", " anything", "no changes", "read-only", "a few", " and whether", "short lines", "under", "$", "123", "yen", "open my calendar", "and", " what is that", " ", "\t", ".", "!", ",", ";", "x"]
    cases = ["never mind, open calendar", "do not edit anything.", "under $ 20 yen", "open my calendar", "open calendar and what is next", "x but   "]
    cases += ["".join(rng.choices(tokens, k=22)) for _ in range(5000)]
    for text in cases:
        assert _strip_cancelled_request_lead(text) == cancelled.sub("", text), text
        assert _is_pure_action_prohibition(text) == bool(prohibition.fullmatch(text)), text
        assert _mentions_under_budget(text) == bool(budget.search(text)), text
        assert _strip_terminal_but(text) == re.sub(r"\s+but\s*$", "", text, flags=re.I), text
        for core in terminal_specs:
            legacy = re.search(core + r"[.!?]*\s*$", text, re.I)
            current = _terminal_clause_match(text, core)
            assert (current.start() if current else None) == (legacy.start() if legacy else None), (core, text)
        match = _WARM_RECALL.fullmatch(text)
        assert _warm_recall_parts(text) == ((match.group("target"), "") if match else None), text
        match = _WARM_RECALL_WITH_FOLLOWUP.fullmatch(text)
        assert _warm_recall_parts(text, with_followup=True) == (
            (match.group("target"), match.group("followup")) if match else None
        ), text


@pytest.mark.parametrize("program", [
    r'''
from src.text_scanning import contains_search_engine_navigation
assert not contains_search_engine_navigation("http://" * 100_000 + "X")
assert contains_search_engine_navigation("http://" * 100_000 + "bing.com/search")
''',
    r'''
from src.turn_contract import (_is_pure_action_prohibition, _mentions_under_budget,
    _strip_cancelled_request_lead, _terminal_clause_match, _warm_recall_parts)
space = " " * 100_000
_strip_cancelled_request_lead("never" + space + "mind" + space + "X")
_terminal_clause_match(", a few and whether " + space + "X;", r"[,.;?]\s*a\s+few(?:\s+and\s+whether\s+[^.;\n]+)?")
_is_pure_action_prohibition("do not add " + space + "X;")
_mentions_under_budget("under" + space + "$" + space + "X")
_warm_recall_parts("open" + space + "my" + space + "calendar" + space + "X")
_warm_recall_parts("open" + space + "my" + space + "calendar" + space + "and" + space + "what " + "x" * 181, with_followup=True)
''',
    r'''
from src.tool_parsing import *
from src.tool_parsing import (_iter_named_blocks, _strip_delimited,
    _GEMMA_TOOL_CALL_OPEN_RE, _GEMMA_TOOL_CALL_CLOSE_RE)
text = "}<|tool_call|>" + "<|tool_call|>call:web_search{" * 20_000
assert list(_iter_named_blocks(text, _GEMMA_TOOL_CALL_OPEN_RE, _GEMMA_TOOL_CALL_CLOSE_RE)) == []
assert _strip_delimited(text, _GEMMA_TOOL_CALL_OPEN_RE, _GEMMA_TOOL_CALL_CLOSE_RE) == text
# Public entry points also stay responsive, including fallback parsers.
text = "}<|tool_call|>" + "<|tool_call|>call:web_search{" * 3000
assert parse_tool_blocks(text) == []
strip_tool_blocks(text)
''',
    r'''
from src.tool_parsing import (_iter_named_blocks, _iter_qwen_python_args,
    _match_qwen_python_call, _QWEN_FUNCTION_OPEN_RE, _QWEN_FUNCTION_CLOSE_RE,
    _QWEN_PARAMETER_OPEN_RE, _QWEN_PARAMETER_CLOSE_RE, parse_tool_blocks)
for opener, closer, text in (
    (_QWEN_FUNCTION_OPEN_RE, _QWEN_FUNCTION_CLOSE_RE, "<function=manage_notes>" * 20_000),
    (_QWEN_PARAMETER_OPEN_RE, _QWEN_PARAMETER_CLOSE_RE, "<parameter=action>" * 20_000),
    (_QWEN_FUNCTION_OPEN_RE, _QWEN_FUNCTION_CLOSE_RE, "<function=manage_notes>a" + "\t" * 100_000 + "x"),
):
    assert list(_iter_named_blocks(text, opener, closer)) == []
assert list(_iter_qwen_python_args("a" * 100_000)) == []
for unit in ("a.", "a-", "a:", "a("):
    flood = unit * 20_000
    assert _match_qwen_python_call(flood) is None
    assert parse_tool_blocks(flood) == []
assert parse_tool_blocks("<function=manage_notes>" * 3000) == []
assert parse_tool_blocks("manage_notes(" + "a" * 100_000 + ")")
''',
    r'''
from src.tool_parsing import strip_angle_tags
for allow_empty in (False, True):
    for replacement in ("", " "):
        for text in ("<" * 200_000, ">" + "<" * 200_000):
            assert strip_angle_tags(text, replacement, allow_empty=allow_empty) == text
        assert strip_angle_tags("<" * 200_000 + ">tail", replacement,
                                allow_empty=allow_empty) == replacement + "tail"
''',
    r'''
from src.tool_parsing import iter_email_addresses
for ascii_only in (False, True):
    for text in ("+" * 100_000, "a@" + "a" * 100_000,
                 "a@" + "." * 100_000, "a@" * 20_000):
        assert list(iter_email_addresses(text, ascii_only=ascii_only)) == []
''',
    r'''
from src.tool_result_summaries import _calendar_listing_row
for text in (
    "- [" + "](#research-" * 30_000,
    "- **" + " **" * 30_000,
    "- when: [" + "](#event-" * 30_000,
):
    _calendar_listing_row(text)
''',
    r'''
from routes.chat_routes import _mentions_pdf_url
from src.text_scanning import contains_search_engine_navigation
from src.turn_contract import _mentions_workspace_artifact, _mentions_workspace_output
workspace = "/workspace/" * 30_000 + "x"
assert not _mentions_workspace_artifact(workspace)
assert not _mentions_workspace_output(workspace)
assert not _mentions_pdf_url("http://" * 30_000 + "x")
assert not contains_search_engine_navigation("http://google." + "..google." * 30_000 + "x")
''',
    r'''
from src.text_scanning import contains_detailed_sequence_request
for text in ("\n" * 100_000 + "x", ("when " * 20_000) + "x"):
    contains_detailed_sequence_request(text)
''',
    r'''
from src.text_scanning import iter_angle_contents, iter_markdown_links, replace_markdown_links_with_labels
for text in ("<" * 100_000, "[" * 100_000,
             ("[x](#session-" * 20_000) + "missing"):
    list(iter_angle_contents(text))
    list(iter_markdown_links(text, target_prefix="#session-"))
    replace_markdown_links_with_labels(text)
''',
    r'''
from src.text_scanning import first_tag_content
for text in (("official " * 30_000) + "x", " " * 100_000 + "x", "<title" * 30_000):
    first_tag_content(text, "title", allow_attributes=True)
''',
])
def test_hostile_parsers_complete_with_a_short_process_deadline(program):
    # A regression cannot wedge pytest: the subprocess is killed at the limit.
    # This includes import overhead; fixed scans themselves take milliseconds.
    subprocess.run([sys.executable, "-c", textwrap.dedent(program)],
                   check=True, timeout=8, capture_output=True, text=True)
