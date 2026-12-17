"""Closure regressions for production CodeQL alerts #1110 through #1129."""

import ast
import itertools
import random
import re
import subprocess
import sys
from pathlib import Path

import pytest

from src.text_scanning import iter_prefixed_token_matches
from src.tool_parsing import _iter_gemma_fallback_items, _parse_gemma_tool_call


PAYLOADS = {
    "note_update": r'''\s+(.+?)\s+so\s+its\s+content\s+is\s+['"]([^'"]+)['"]''',
    "email_mutation": r"\s+(?:all|every|the)?\s*(?:my\s+)?(.+?)\s+(?:emails?|mail|messages?)\b",
    "checklist": r"\s+(.+?)\s+with\s+(.+?)$",
    "tag": r"\s+(?:the\s+)?(.+?)\s+tag\s+to\s+#?([a-z][a-z0-9_-]{1,30})\b",
    "change": r"\s+(.+?)\s+to\s+(.+?)(?=\s+(?:in|and|then|before)\b|[.;]|$)",
    "replace": r"\s+(.+?)\s+with\s+(.+?)(?=\s+(?:in|and|then|before)\b|[.;]|$)",
}


def test_gemma_fallback_preserves_permissive_values_and_multiline_failures():
    legacy = re.compile(r'''(\w+)\s*:\s*["']?(.*?)["']?(?=\s*,\s*\w+\s*:|\s*\})''')
    cases = ["{query: hello, x: 'world'}", "{query:'a,b:c'}", "a:\n\t}", "0:\t\tX", "a:'', b: }", "a: multiline\nfails, b: ok}"]
    rng = random.Random(1128)
    tokens = ["a", "b", "0", ":", ",", "}", "'", '"', " ", "\t", "\n", "\u2003"]
    cases += ["".join(rng.choices(tokens, k=40)) for _ in range(15000)]
    for text in cases:
        expected = [(match.group(1), match.group(2).strip()) for match in legacy.finditer(text)]
        assert list(_iter_gemma_fallback_items(text)) == expected, text
    block = _parse_gemma_tool_call("web_search", "{query: hello world}")
    assert block.tool_type == "web_search"
    assert block.content == "hello world"


def _regex_literals(path):
    root = Path(__file__).resolve().parents[1]
    tree = ast.parse((root / path).read_text())
    return [node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)]


def test_terminal_read_only_removal_preserves_comma_and_whitespace_behavior():
    legacy = (
        r"[.!?]\s*read[- ]only(?:\s+(?:please|pls|plz))?\s*,?\s*"
        r"(?:do\s+not|don['’]?t|dont)\s+(?:change|edit|modify)\s+"
        r"(?:or\s+send\s+)?anything[.!?]*\s*$"
    )
    current = next(p for p in _regex_literals("src/turn_contract.py") if p.startswith(r"[.!?]\s*+read[- ]only"))
    for space, optional, comma, ending in itertools.product(
        ["", " ", "\t", "\n\t"], ["", " please", " pls"], ["", ","], ["", ".", "!?", "X"],
    ):
        text = "open calendar!read only" + optional + space + comma + space + "do not edit anything" + ending
        assert re.sub(current, "", text, flags=re.I) == re.sub(legacy, "", text, flags=re.I), text


def test_calendar_digit_guard_prevents_suffix_retries_without_changing_units():
    patterns = [p for p in _regex_literals("src/tools/calendar.py") if p.startswith(r"(?<!\d)(\d+)\s*")]
    assert len(patterns) == 4
    for pattern in patterns:
        legacy = pattern.replace(r"(?<!\d)", "")
        for value in ("10 minutes", "1hr30m", "９ hours", "12\tmin", "0" * 2000 + "X"):
            match = re.search(pattern, value)
            old = re.search(legacy, value)
            assert (match.groups() if match else None) == (old.groups() if old else None)


def test_prefixed_token_helper_tests_only_one_failed_prefix_per_token():
    class Counted:
        def __init__(self):
            self.calls = 0
            self.regex = re.compile(r"/workspace/[^\s]+\.txt\b")
        def match(self, text, pos):
            self.calls += 1
            return self.regex.match(text, pos)
    parser = Counted()
    flood = "/workspace/" * 10000 + "X"
    assert list(iter_prefixed_token_matches(flood, re.compile(r"/workspace/"), parser, re.compile(r"\S*"))) == []
    assert parser.calls == 1


@pytest.mark.parametrize("program", [
    "from src.tool_parsing import _iter_gemma_fallback_items as f; assert list(f('0'*100000+'X')) == []; assert list(f('0:'+'\\t'*100000+'X')) == []",
    "from src.tool_parsing import _iter_gemma_fallback_items as f; assert len(list(f('a:x,'*50000+'b:y}'))) == 50001",
    "from src.turn_contract import _read_request_and_limit as f; f('open calendar!read only'+'\\t'*100000+'X')",
])
def test_induced_defects_complete_under_process_deadline(program):
    subprocess.run([sys.executable, "-c", program], check=True, timeout=8, capture_output=True, text=True)


def test_read_only_reproducer_related_limit_prefixes_preserve_matches():
    literals = _regex_literals("src/turn_contract.py")
    natural = next(p for p in literals if p.startswith(r"(?:[,.;?]|[—–-]|(?<!\s)\s++but"))
    conversational = next(p for p in literals if p.startswith(r"(?:[,.;?]\s*|(?<!\s)\s++)"))
    rng = random.Random(1129)
    tokens = ["open calendar", "read only", " ", "\t", "\n", ",", "but", "only", "need", "just", "first", "3", "titles", "and", "status", "maybe", "keep it to", "top", "short"]
    cases = ["open calendar only 3", "open calendar but only need 3 titles", "open calendar keep it to 3", "x only\t\tX"]
    cases += ["".join(rng.choices(tokens, k=15)) for _ in range(5000)]
    # The full pattern includes the count expression concatenated between
    # literals. Obtain it from the real production search call, rather than
    # testing only the first source-code fragment.
    from src import turn_contract
    counts = turn_contract._READ_COUNT
    natural_tail = (
        r"(?:\s+(?:short\s+)?(?:titles?|items?|results?|entries?|names?|ones?|bits?|things?))?"
        r"(?:\s*(?:and|\+)\s+(?:their\s+)?(?:status(?:es)?|states?))?"
        r"(?:\s*(?:\+|and)\s+(?:whether|if)\s+[^.;\n]+)?[.!?]*\s*$"
    )
    conversational_tail = r")(?:\s+(?:short\s+)?(?:titles?|items?|results?|entries?|names?|ones?))?[.!?]*\s*$"
    patterns = [natural + counts + r")" + natural_tail, conversational + counts + conversational_tail]
    for current in patterns:
        legacy = current.replace(r"(?<!\s)", "").replace(r"\s++", r"\s+").replace(r"\s*+", r"\s*")
        for text in cases:
            new = re.search(current, text, re.I)
            old = re.search(legacy, text, re.I)
            assert ((new.span(), new.groups()) if new else None) == ((old.span(), old.groups()) if old else None)


@pytest.mark.parametrize("program", [
    "from routes.chat_helpers import _normalize_thinking as f; assert f('a'+'\\n\\n'*100000+'X') == 'a'+'\\n\\n'*100000+'X'",
    "from src.tool_parsing import _iter_qwen_python_args as f; assert list(f('a='+'\\t'*100000+',')) == [('a', '\\t')]",
])
def test_unchanged_linear_alert_shapes_complete_under_process_deadline(program):
    subprocess.run([sys.executable, "-c", program], check=True, timeout=8, capture_output=True, text=True)
