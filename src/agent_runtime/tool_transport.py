"""How a model route is told about tools: as native schemas or as text.

Most routes take function schemas in the request. Some cannot: ChatGPT
Subscription, an endpoint whose native tools are switched off, a server without
a tool parser, or OpenAI's chat endpoint with GPT-6. Those get the schemas in
the prompt and answer with ``<tool_call>`` blocks, which the engine validates
and runs in the same way.
"""
from __future__ import annotations

import json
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


class TextCallFilter:
    """Keep ``<tool_call>`` blocks out of the text that the reader sees arrive.

    A block in quotes, in code or in a quotation is an example, which the engine
    does not run. That one stays visible.
    """

    _OPEN, _CLOSE = "<tool_call>", "</tool_call>"

    def __init__(self) -> None:
        self._inside = False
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
            tag = self._CLOSE if self._inside else self._OPEN
            before, found, after = text.partition(tag)
            if found:
                if self._inside:
                    self._inside = False
                else:
                    show(before)
                    if self._is_example():
                        show(tag)
                    else:
                        self._inside = True
                text = after
                continue
            keep = next((size for size in range(min(len(tag) - 1, len(text)), 0, -1)
                         if text.endswith(tag[:size])), 0)
            if not self._inside:
                show(text[:len(text) - keep])
            self._tail = text[len(text) - keep:]
            return "".join(visible)

    def _is_example(self) -> bool:
        line = self._line.lstrip()
        return (self._in_code_block or line.startswith((">", "```", "~~~")) or line.count("`") % 2 == 1
                or line.endswith(('"', "\u201c", "'")))

    def finish(self) -> str:
        """What was held back in case a tag followed."""
        rest, self._tail = "" if self._inside else self._tail, ""
        return rest
