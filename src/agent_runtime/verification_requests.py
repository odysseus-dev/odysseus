"""Literal verification commands named in a trusted user instruction.

Recognising a requested command is not authority to execute it: execution still
passes through the dispatcher, policy and approval path unchanged. This module
only answers "which command text did the user literally ask to have run?" so
the completion gate can require command-specific evidence.

Rules (deliberately small; this is not a shell parser):

* Only the user's own instruction text is read. Model output, retrieved
  documents and tool results never reach this function; text the message
  producers append for attached files is cut off at their known markers.
* A command is returned verbatim as the user typed it. Nothing is rebuilt,
  completed, trimmed to a guess, or inferred from natural language.
* Negated, conditional, modal and example uses ("do not run", "for example
  run", "if ... run") name nothing.
* Only a command the existing test-command detector accepts is a verification
  request. Any other command the user asks to run ("run `ls -la`") is an
  ordinary instruction and names no requirement.
* A verification directive whose command cannot be delimited safely is reported
  as ``unresolved`` and never becomes a required command.
* Matching a command to an executed one is literal (the command text up to
  whitespace), not semantic equivalence: a ``cd`` or environment prefix, other
  flags or another order are different commands.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
import shlex

from .identity import TUI_PYTHON_RUNNER_SETUP, executable_words, is_test_command

_MAX_INSTRUCTION_CHARS = 20_000
_MAX_COMMANDS = 8

_DIRECTIVE = re.compile(r"\b(?:re-?run|run|execute)\b(?!\w|-)", re.IGNORECASE)
_NEGATION = re.compile(
    r"\b(?:do\s*n[o']t|don'?t|never|without|avoid|not|no\s+need\s+to|shouldn'?t|mustn'?t|"
    r"cannot|can'?t|won'?t|instead\s+of)\b", re.IGNORECASE)
_HISTORICAL_OR_DEFERRED = re.compile(
    r"\b(?:"
    r"(?:did|tried\s+to|trying\s+to|attempted\s+to|attempting\s+to|managed\s+to|wanted\s+to|"
    r"already|previously|earlier)\s+(?:(?:also|actually|already|just)\s+)*"
    r"|"
    r"(?:before|prior\s+to|rather\s+than)\s+(?:(?:you|we|i|they|one)\s+)?(?:(?:also|actually|already|just)\s+)*"
    r"|"
    r"(?:i|we|they|he|she|user)\s+(?:had|have)\s+(?:(?:already|previously|just|also)\s+)*"
    r"|"
    r"(?:why|how)\s+(?:did|would)\s+(?:you|we)\s+(?:(?:also|actually|already|just)\s+)*"
    r"|"
    r"how\s+(?:to|do\s+(?:i|we|you)|can\s+(?:i|we|you))\s+"
    r")$",
    re.IGNORECASE,
)
_NON_BINDING = re.compile(
    r"\b(?:for\s+example|for\s+instance|e_g_|i_e_|such\s+as|example|if|unless|"
    r"could|can|may|might|would|optionally|maybe|perhaps|suppose|imagine|says?|said|states?|"
    r"means?)\b", re.IGNORECASE)
_POLITE_REQUEST = re.compile(
    r"(?:(?:can|could|would|will)\s+you|(?:i|we)(?:'d|\s+would)\s+like\s+(?:you\s+)?to|"
    r"(?:i|we)\s+(?:want|need)\s+you\s+to)\s+(?:please\s+)?$", re.IGNORECASE)
_FORGET = re.compile(r"\b(?:do\s*n[o']t|don'?t)\s+forget\s+to\b", re.IGNORECASE)
_BOUNDARY = re.compile(r"[.!?;:]\s|\n")

#: "run the tests using `cmd`": filler between the directive and a backticked command.
_FILLER = re.compile(
    r"\s*:?\s*(?:(?:the|all|our|my|these|those|unit|full|test|tests|suite|checks?|verification)\s+)*"
    r"(?:(?:using|with|via|by|through|as)\s+|:\s*)?", re.IGNORECASE)
_SPAN_CONTINUATION = re.compile(
    r"\s*(?:,\s*(?:and\s+|then\s+)?|;\s*|and\s+then\s+|and\s+|then\s+|&\s*)"
    r"(?:(?:re-?run|run|execute)\s+)?(?=`)", re.IGNORECASE)
#: A word after a backticked command that continues it ("run `pytest` on x.py"): the
#: user's command is then incomplete in our reading and is not reconstructed.
_ARGUMENT_CONTINUATION = re.compile(
    r"\s*(?:on|against|with|for|in|using|from|under|inside|at|across|over|within)\b", re.IGNORECASE)
#: Runner invocations recognised in prose. Only an explicit interpreter command is read as an
#: exact request: "run pytest -q" names a runner, and any equivalent realisation of it
#: (``python -m pytest -q``, the TUI's interpreter selection) is the same request, so it is
#: recorded as unresolved and the generic rule applies.
_COMMAND_START = re.compile(
    r"(?:python(?:\d+(?:\.\d+)*)?|pytest|py\.test|npm|pnpm|yarn|make|cargo|go|\./\S+)(?=\s|$)")
_EXPLICIT_INTERPRETER = re.compile(r"python(?:\d+(?:\.\d+)*)?\s+\S")
_RUNNER_MENTION = re.compile(
    r"\b(?:pytest|py\.test|unittest|nosetests|tox|(?:npm|pnpm|yarn)\s+(?:run\s+)?test|"
    r"(?:make|cargo|go)\s+test)\b", re.IGNORECASE)
_PROSE_WORDS = frozenset({
    "and", "then", "but", "also", "afterwards", "afterward", "finally", "so", "because", "which",
    "while", "once", "after", "before", "report", "summarize", "summarise", "confirm", "explain",
    "tell", "paste", "include"})


@dataclass(frozen=True)
class VerificationRequests:
    commands: tuple[str, ...] = ()     # test commands the completion gate requires
    unresolved: tuple[str, ...] = ()   # test-runner text that could not be read literally
    # Every binding backticked command after "run"/"execute", of any kind. Only the flag-on
    # recovery controller uses it (to keep treating the user's typed command as the exact
    # request); the gate never does.
    literal: tuple[str, ...] = ()


#: Where the producers of the user message append attached-file text to it
#: (``document_processor.build_user_content``). Everything from the first marker on is document
#: content, not the user's instruction.
_ATTACHMENT_START = re.compile(
    r"\n=== File: |\n\n\[(?:PDF content|PDF attached|PDF processed|PDF processing|Page \d|Document content|"
    r"Attached |Attachment |Legacy Word|Form attached|Image attached|Image: |Audio attached|"
    r"Failed to read attached|The complete attached files are in the workspace)")


#: Wrapper produced by ``routes/skills_routes.py`` (``POST /api/skills/{id}/invoke``).
#: Everything inside ``--- BEGIN SKILL --- ... --- END SKILL ---`` is stored skill prose,
#: not the user's own request. Scanning end markers stops before any attachment boundary
#: so untrusted attachment text cannot spoof ``--- END SKILL ---\n\nRequest:`` to hijack
#: the user's request, while a spoofed marker inside the skill body itself is skipped.
_SKILL_INVOCATION_BEGIN = re.compile(
    r"\A[ \t]*Apply the skill below to my request, following its Procedure / Pitfalls / Verification\."
    r"[ \t]*\r?\n\r?\n--- BEGIN SKILL ---[ \t]*\r?\n",
)
_SKILL_INVOCATION_END = re.compile(
    r"\r?\n--- END SKILL ---[ \t]*\r?\n\r?\nRequest:[ \t]*",
)
_EMPTY_SKILL_REQUEST_PLACEHOLDER = "(use the skill as appropriate)"


def _text_from_content(text) -> str:
    if isinstance(text, list):
        return "\n\n".join(
            block["text"] for block in text
            if isinstance(block, dict) and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        )
    return str(text or "")


def user_request_text(text: str) -> str:
    """The user's own words: without slash-skill wrapper or appended attachment text."""
    value = _text_from_content(text)
    skill_stripped = False
    begin_match = _SKILL_INVOCATION_BEGIN.match(value)
    if begin_match:
        end_matches = list(_SKILL_INVOCATION_END.finditer(value, begin_match.end()))
        if end_matches:
            chosen = end_matches[0]
            for candidate in end_matches[1:]:
                if _ATTACHMENT_START.search(value, chosen.end(), candidate.start()):
                    break
                chosen = candidate
            value = value[chosen.end():]
            skill_stripped = True
    match = _ATTACHMENT_START.search(value)
    if match:
        value = value[:match.start()]
    if skill_stripped and value.strip() == _EMPTY_SKILL_REQUEST_PLACEHOLDER:
        return ""
    return value


def _mask_fenced_code(text: str) -> str:
    return re.sub(r"```[\s\S]*?```|~~~[\s\S]*?~~~", lambda m: re.sub(r"[^\n]", " ", m.group()), text)


def _directive_is_binding(text: str, start: int) -> bool:
    """False when the directive is negated, conditional, modal, quoted, historical, deferred or an example."""
    line_start = text.rfind("\n", 0, start) + 1
    prefix = text[line_start:start]
    if prefix.count('"') % 2:
        return False  # inside a double-quoted passage
    window = prefix[-80:]
    boundaries = list(_BOUNDARY.finditer(window))
    if boundaries:
        window = window[boundaries[-1].end():]
    # Negation scopes over the words since the last comma: "do not edit X, then run `y`" binds.
    negated_scope = _FORGET.sub(" ", re.split(r"[,;]", window)[-1])
    if _NEGATION.search(negated_scope):
        return False
    if _HISTORICAL_OR_DEFERRED.search(window):
        return False
    polite = _POLITE_REQUEST.search(window)
    clause = window[:polite.start()] if polite else window
    return polite is not None or not _NON_BINDING.search(clause)


def _literal_command(candidate: str) -> str:
    """The text as typed when it is one foreground command, else ``""``."""
    command = candidate.strip()
    return command if command and "\n" not in command and executable_words(command) else ""


def _unbackticked(line_rest: str, commands: list[str], unresolved: list[str]) -> bool:
    """File a directive followed by an unbackticked command; True when the line was consumed.

    A command is read only when it starts with an explicit interpreter and is the whole rest of
    the line (a trailing sentence period attached to the last word is punctuation). Prose after
    it, or a runner invoked without an interpreter, is never trimmed or completed: when it names
    a test runner it is recorded as unresolved, otherwise it is not a verification request.
    """
    rest = line_rest.strip()
    if not _COMMAND_START.match(rest):
        return False
    if len(rest.split()[-1]) > 1 and rest[-1] in ".!?":
        rest = rest[:-1]
    command = _literal_command(rest) if _EXPLICIT_INTERPRETER.match(rest) else ""
    if command and not any(word.lower() in _PROSE_WORDS or word.endswith(",")
                           for word in executable_words(command)[1:]):
        if is_test_command(command):
            commands.append(command)
        return True
    if _RUNNER_MENTION.search(rest):
        unresolved.append(rest)
    return True


def requested_verification_commands(instruction: str) -> VerificationRequests:
    """Test commands the user explicitly asked to run, verbatim, in instruction order."""
    text = _mask_fenced_code(user_request_text(instruction)[:_MAX_INSTRUCTION_CHARS])
    text = re.sub(r"\b([ei])\.([gi])\.", lambda m: f"{m.group(1)}_{m.group(2)}_", text, flags=re.IGNORECASE)
    commands: list[str] = []
    unresolved: list[str] = []
    literal: list[str] = []
    consumed = 0
    for directive in _DIRECTIVE.finditer(text):
        if directive.start() < consumed or not _directive_is_binding(text, directive.start()):
            continue
        line_end = text.find("\n", directive.end())
        line_rest = text[directive.end(): line_end if line_end >= 0 else len(text)]
        offset = directive.end()
        filler = _FILLER.match(line_rest)
        position = filler.end() if filler else 0
        if line_rest[position:position + 1] == "`":
            while True:
                close = line_rest.find("`", position + 1)
                if close < 0:
                    break
                span = line_rest[position + 1:close]
                position = close + 1
                consumed = offset + position
                command = _literal_command(span)
                if command:
                    literal.append(command)
                tail = line_rest[position:]
                continues = _SPAN_CONTINUATION.match(tail)
                if command and is_test_command(command):
                    if not continues and _ARGUMENT_CONTINUATION.match(tail):
                        unresolved.append(span.strip())       # "run `pytest` on x.py": not completed
                    else:
                        commands.append(command)
                elif not command and _RUNNER_MENTION.search(span):
                    unresolved.append(span.strip())           # a pipeline etc. cannot be matched literally
                if not continues:
                    break
                position += continues.end()
            continue
        if _unbackticked(line_rest, commands, unresolved):
            consumed = offset + len(line_rest)
    return VerificationRequests(
        tuple(dict.fromkeys(commands))[:_MAX_COMMANDS], tuple(dict.fromkeys(unresolved))[:_MAX_COMMANDS],
        tuple(dict.fromkeys(literal))[:_MAX_COMMANDS])


def _text(command: str) -> str:
    return " ".join(str(command or "").split())


def command_matches(executed: str, required: str) -> bool:
    """Whether an executed shell command is literally the required one.

    Equal command text up to whitespace and nothing more: ``cd sub && cmd``, an environment
    prefix, other flags or another order are different commands. The one bridge is the
    server-owned TUI prelude, which only selects the interpreter and may stand in for a
    ``python``/``python3`` request whose remaining words are identical.
    """
    wanted = _text(required)
    if not wanted or not _text(executed):
        return False
    if _text(executed) == wanted:
        return True
    if not str(executed).strip().startswith(TUI_PYTHON_RUNNER_SETUP):
        return False
    executed_words = executable_words(executed)
    try:
        required_words = shlex.split(required)
    except ValueError:
        return False
    return bool(executed_words and required_words and executed_words[0] == "python"
                and re.fullmatch(r"python\d*(?:\.\d+)*", required_words[0]) is not None
                and list(executed_words[1:]) == required_words[1:])
