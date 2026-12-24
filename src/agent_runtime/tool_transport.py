"""How a model route is told about tools: as native schemas or as text.

Most routes take function schemas in the request. Some cannot: ChatGPT
Subscription, an endpoint whose native tools are switched off, a server without
a tool parser, or OpenAI's chat endpoint with GPT-6. Those get the schemas in
the prompt and answer with ``<tool_call>`` blocks, which the engine validates
and runs in the same way.

A model can also write its calls as text although it got native schemas, when
the server does not recognize the layout it was trained on. ``read_text_calls``
turns the common layouts into ordinary calls.
"""
from __future__ import annotations

import json
import re
import time
from typing import Any, Mapping, Sequence

# A server can be restarted with a tool parser, so a refusal is not kept for long.
REJECTION_SECONDS = 600
_rejected_until: dict[tuple[str, str], float] = {}


# The layout that most open models are trained on.
_TEXT_TOOLS = """

# Tools

You may call one or more functions to assist with the user query.

You are provided with function signatures within <tools></tools> XML tags:
<tools>
{signatures}
</tools>

For each function call, return a json object with function name and arguments within <tool_call></tool_call> XML tags:
<tool_call>
{{"name": <function-name>, "arguments": <args-json-object>}}
</tool_call>
The result of a call follows in the next message."""


def _route(url: Any, model: Any) -> tuple[str, str]:
    return str(url or "").strip().rstrip("/"), str(model or "").strip()


def remember_native_tools_rejected(url: str, model: str) -> None:
    """Use the text form for this route for a while."""
    now = time.monotonic()
    for route in [route for route, until in _rejected_until.items() if until <= now]:
        del _rejected_until[route]
    _rejected_until[_route(url, model)] = now + REJECTION_SECONDS


def takes_tools_as_text(url: str, model: str, *, owner: str | None = None,
                        headers: Mapping[str, str] | None = None) -> bool:
    """Whether *model* at *url* has to read its tools from the prompt."""
    from src.llm_core import refuses_native_tools
    from src.model_profiles import ODYSSEUS_COMPACT_TOOL_SCHEMA_PROFILE, tool_schema_profile

    from .model_tool_surface import endpoint_supports_tools

    if _rejected_until.get(_route(url, model), 0) > time.monotonic() or refuses_native_tools(url, model):
        return True
    # These models are trained on native calls, whatever an old setting says.
    if tool_schema_profile(model) == ODYSSEUS_COMPACT_TOOL_SCHEMA_PROFILE:
        return False
    return endpoint_supports_tools(url, owner=owner, headers=headers) is False


def text_tools_prompt(prompt: str, schemas: Sequence[Mapping[str, Any]]) -> str:
    """The system prompt for a route that reads its tools from the prompt."""
    from backend.agent.prompt_tools import describe_text_tools

    signatures = "\n".join(json.dumps(schema, ensure_ascii=False, separators=(",", ":")) for schema in schemas)
    return describe_text_tools(prompt) + _TEXT_TOOLS.format(signatures=signatures)


# The tags around the calls of a round. DeepSeek marks its own with "DSML".
_ENVELOPES = {
    "<tool_call>": "</tool_call>",
    "<minimax:tool_call>": "</minimax:tool_call>",
    "<function_calls>": "</function_calls>",
    **{f"<{bar}DSML{bar}{name}>": f"</{bar}DSML{bar}{name}>"
       for bar in ("\uff5c", "\uff5c\uff5c") for name in ("tool_calls", "function_calls")},
}
_OPEN = re.compile("|".join(map(re.escape, _ENVELOPES)))
_ANY_TAG = re.compile("|".join(map(re.escape, (*_ENVELOPES, *_ENVELOPES.values()))) + r"|<tool_call\b")

# Text that only shows a call: code, quotations and quoted envelopes. It is
# masked at its original offsets, so that a real call is still read from the
# original bytes and Markdown inside its arguments stays intact.
_EXAMPLE = re.compile(
    r"^[ \t]*(?P<fence>`{3,}|~{3,})[^\n]*(?:\n.*?^[ \t]*(?P=fence)[`~]*[ \t]*$|.*\Z)"
    r"|^[ \t]*>[^\n]*|(?<!`)(?P<ticks>`+)(?!`).*?(?P=ticks)(?!`)"
    rf"|[\"\u201c'](?:{_OPEN.pattern}).*?(?:{'|'.join(map(re.escape, _ENVELOPES.values()))})[\"\u201d']",
    re.S | re.M)

# Layouts that are not read. Each needs the opening of an actual call, not the
# bare name of the format.
_OTHER_LAYOUT = re.compile(
    r"<\|tool_call\|>|<\uff5ctool\u2581call\u2581begin\uff5c>|<(?:function_call|function_model)>\s*\{|"
    r"\bcall:[\w.-]+\s*\{|<\s*invoke\s+name\s*=|[\uff5c|]\s*DSML\s*[\uff5c|]|\[/TOOL_CALL\]|</tool_code>|"
    r"(?:\[TOOL_CALL\]|<tool_code>)\s*(?:\{|[\w.-]+\s*\()", re.I)

_DSML_TAG = re.compile(r"(</?)\uff5c+DSML\uff5c+")
_SPACE = re.compile(r"\s*")
_EMPTY_FUNCTION = re.compile(r"\s*<function>\s*</function>")
_FUNCTION = re.compile(r"""\s*(?:<function=(?P<qwen>[\w.:-]+)>|<invoke\s+name=(?P<q>["'])(?P<invoke>[\w.:-]+)(?P=q)\s*>)""")
_PARAMETER = re.compile(
    r"""\s*(?:<parameter=(?P<qwen>[\w.-]+)>|<parameter\s+name=(?P<q>["'])(?P<name>[\w.-]+)(?P=q)"""
    r"""(?:\s+string=["'](?P<string>true|false)["'])?\s*>)""")
_PARAMETER_END = re.compile(r"</parameter>(?=\s*(?:<parameter[=\s]|</function>|</invoke>))")


class TextCallError(ValueError):
    """The text holds a call that is cut off or that cannot be read."""


def _without_examples(text: str) -> str:
    return _EXAMPLE.sub(lambda match: " " * len(match.group()), text)


def _envelopes(prose: str) -> list[tuple[int, int, int, int]]:
    """Start and end of each complete envelope, and of what is inside it."""
    found, position = [], 0
    while opening := _OPEN.search(prose, position):
        closing = _ENVELOPES[opening.group()]
        end = prose.find(closing, opening.end())
        if end < 0:
            break
        position = end + len(closing)
        found.append((opening.start(), position, opening.end(), end))
    return found


def _outside(text: str, found: Sequence[tuple[int, int, int, int]]) -> list[str]:
    edges = [0, *(edge for start, end, *_ in found for edge in (start, end)), len(text)]
    return [text[edges[i]:edges[i + 1]] for i in range(0, len(edges), 2)]


def without_text_calls(text: str) -> str:
    """The prose around the calls. Examples stay."""
    return " ".join(_outside(text, _envelopes(_without_examples(text)))).strip()


def tries_a_text_call(text: str) -> bool:
    """Whether *text* calls a tool, also when the call is cut off or unknown."""
    prose = _without_examples(text)
    return bool(_ANY_TAG.search(prose) or _OTHER_LAYOUT.search(prose))


def read_text_calls(text: str, functions: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The calls in *text* as ``{"name", "arguments"}``, or ``TextCallError``.

    *functions* are the offered schemas by name. They say which arguments are
    numbers, lists and so on, because the tagged layouts hold everything as text.
    Nothing is repaired: one call that cannot be read rejects them all.
    """
    prose = _without_examples(text)
    found = _envelopes(prose)
    rest = " ".join(_outside(prose, found))
    if (_ANY_TAG.search(rest) or _OTHER_LAYOUT.search(rest)
            or any(_ANY_TAG.search(prose, start, end) for *_, start, end in found)):
        raise TextCallError("Incomplete or unsupported textual tool batch")
    calls = []
    for *_, start, end in found:
        body = text[start:end].strip()
        calls += [_json_call(body)] if body.startswith("{") else _tagged_calls(body, functions)
    return calls


def _json_call(body: str) -> dict[str, Any]:
    from src.tool_parsing import _strict_json_loads

    item = _strict_json_loads(body)
    if not isinstance(item, dict) or not isinstance(item.get("arguments"), dict):
        raise TextCallError("Textual arguments must be an explicit object")
    return {"name": item.get("name"), "arguments": item["arguments"]}


def _tagged_calls(body: str, functions: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
    """``<function=name><parameter=key>value`` or ``<invoke name="name">`` calls."""
    body = _DSML_TAG.sub(r"\1", body)
    calls, position = [], 0
    while position < len(body):
        # Some Qwen models write an empty pair before the real call.
        if empty := _EMPTY_FUNCTION.match(body, position):
            position = empty.end()
            continue
        function = _FUNCTION.match(body, position)
        if not function:
            if body[position:].strip():
                break
            position = len(body)
            continue
        name = function["qwen"] or function["invoke"]
        properties = ((functions.get(name) or {}).get("parameters") or {}).get("properties") or {}
        arguments, position = {}, function.end()
        while parameter := _PARAMETER.match(body, position):
            end = _PARAMETER_END.search(body, parameter.end())
            key = parameter["qwen"] or parameter["name"]
            if not end or key in arguments:
                raise TextCallError(f"Argument {key!r} is cut off or given twice")
            arguments[key] = _tagged_value(body[parameter.end():end.start()], properties.get(key), parameter["string"])
            position = end.end()
        closing = "</function>" if function["qwen"] else "</invoke>"
        position = _SPACE.match(body, position).end()
        if not body.startswith(closing, position):
            break
        position += len(closing)
        calls.append({"name": name, "arguments": arguments})
    if position < len(body) or not calls:
        raise TextCallError("Incomplete or unsupported textual tool batch")
    return calls


def _tagged_value(raw: str, schema: Any, string: str | None) -> Any:
    from src.tool_parsing import _strict_json_loads

    # The layout puts the value on lines of its own.
    value = raw.removeprefix("\n").removesuffix("\n")
    if string == "true" or string is None and "string" in (types := _json_types(schema)):
        return value
    if string is None and not types:
        return value
    try:
        return _strict_json_loads({"True": "true", "False": "false", "None": "null"}.get(value.strip(), value))
    except ValueError:
        return value  # The schema check names the argument.


def _json_types(schema: Any) -> set[str]:
    if not isinstance(schema, Mapping):
        return set()
    own = schema.get("type")
    types = {own} if isinstance(own, str) else set(own or ())
    for option in (*(schema.get("anyOf") or ()), *(schema.get("oneOf") or ())):
        types |= _json_types(option)
    if not types and "enum" in schema:
        types = {"string"}
    return types


class TextCallFilter:
    """Keep tool calls out of the text that the reader sees arrive.

    A call in quotes, in code or in a quotation is an example, which the engine
    does not run. That one stays visible.
    """

    def __init__(self) -> None:
        self._closing = ""
        self._tail = ""
        self._line = ""
        self._in_code_block = False

    def feed(self, delta: str) -> str:
        """The visible part of *delta*. A tag can be split over several pieces."""
        text, self._tail = self._tail + delta, ""
        visible = []

        def show(part: str) -> None:
            visible.append(part)
            *lines, rest = part.split("\n")
            for line in lines:
                if (self._line + line).lstrip().startswith(("```", "~~~")):
                    self._in_code_block = not self._in_code_block
                self._line = ""
            self._line += rest

        while True:
            if self._closing:
                _, found, after = text.partition(self._closing)
                if found:
                    self._closing, text = "", after
                    continue
            elif opening := _OPEN.search(text):
                show(text[:opening.start()])
                if self._is_example():
                    show(opening.group())
                else:
                    self._closing = _ENVELOPES[opening.group()]
                text = text[opening.end():]
                continue
            keep = self._start_of_a_tag(text)
            if not self._closing:
                show(text[:len(text) - keep])
            self._tail = text[len(text) - keep:]
            return "".join(visible)

    def _start_of_a_tag(self, text: str) -> int:
        """How many characters at the end can still become the next tag."""
        tags = (self._closing,) if self._closing else tuple(_ENVELOPES)
        start = text.rfind("<", -max(map(len, tags)))
        return len(text) - start if start >= 0 and any(tag.startswith(text[start:]) for tag in tags) else 0

    def _is_example(self) -> bool:
        line = self._line.lstrip()
        return (self._in_code_block or line.startswith((">", "```", "~~~")) or line.count("`") % 2 == 1
                or line.endswith(('"', "\u201c", "'")))

    def finish(self) -> str:
        """What was held back in case a tag followed."""
        rest, self._tail = "" if self._closing else self._tail, ""
        return rest
