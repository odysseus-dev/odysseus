"""Check what a reply says about the app's own records against this turn's tool calls.

"I've added the event to your calendar" stays in the reply when a matching
operation of the turn succeeded. Documents, notes and memories have receipts
with a revision (see ``EvidenceLedger.resource_commits``), so a claim that one
was created or changed is checked there. Only their deletion is checked here.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from backend.agent.capabilities import EMAIL_DRAFT_TOOLS

CREATE, UPDATE, DELETE = "create", "update", "delete"

# How people refer to what each tool manages.
_RECORD_WORDS = {
    "manage_calendar": r"calendar|events?|appointments?|meetings?|reminders?",
    "manage_tasks": r"tasks?|reminders?|automations?|schedules?",
    "manage_contact": r"contacts?|address\s+book",
    "manage_session": r"chats?|conversations?|sessions?|title",
    "manage_skills": r"skills?",
    "manage_settings": r"settings?|preferences?",
    "manage_endpoints": r"endpoints?|models?",
    "manage_webhooks": r"webhooks?",
    "manage_tokens": r"tokens?",
    "manage_mcp": r"mcp|connections?",
    "manage_notes": r"notes?|checklists?|lists?|reminders?",
    "manage_memory": r"memory|memories",
    "manage_documents": r"documents?",
    "ui_control": r"themes?",
    "generate_image": r"images?|pictures?|illustrations?|photos?",
    "edit_image": r"images?|pictures?|illustrations?|photos?",
    **{tool: r"drafts?|repl(?:y|ies)|e-?mails?|messages?" for tool in EMAIL_DRAFT_TOOLS},
}
_DELETION_ONLY = frozenset({"manage_notes", "manage_memory", "manage_documents"})
_TOOL_KINDS = {
    "generate_image": frozenset({CREATE}),
    "edit_image": frozenset({CREATE, UPDATE}),
    **{tool: frozenset({CREATE}) for tool in EMAIL_DRAFT_TOOLS},
}
_VERB = re.compile(
    r"\b(created|added|updated|edited|modified|wrote|written|saved|stored|fixed|configured|published|deleted)\b", re.I)
_VERB_KINDS = {
    "created": {CREATE}, "deleted": {DELETE}, "published": {UPDATE},
    **dict.fromkeys(("added", "updated", "edited", "modified", "wrote", "written", "saved", "stored",
                     "fixed", "configured"), {CREATE, UPDATE}),
}
# Things that the app's own tools do not change.
_ELSEWHERE = re.compile(
    r"\b(?:files?|folders?|director(?:y|ies)|scripts?|code|functions?|class(?:es)?|tests?|commands?|servers?|"
    r"services?|repositor(?:y|ies)|repo|branch(?:es)?|commits?|pull\s+requests?|packages?|databases?|config(?:uration)?s?|"
    r"(?:web)?sites?|deployments?|remote|e-?mails?|messages?|documents?|notes?|memory|memories)\b", re.I)
_QUOTED = re.compile(
    r"\"([^\"\n]+)\"|\u201c([^\u201d\n]+)\u201d|(?<!\w)'([^'\n]+)'(?!\w)|`([^`\n]+)`|"
    r"\b([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\b", re.I)
_NUMBERS = {word: n for n, word in enumerate(
    "one two three four five six seven eight nine ten".split(), 1)} | {"both": 2}


@dataclass(frozen=True)
class ApplicationWrite:
    """One attempted change of the app's own records."""
    tool: str
    kinds: frozenset[str]
    succeeded: bool
    action_id: str
    # Arguments and the tool's own result: the names that a claim may quote.
    details: str
    records: int = 1


def application_write(tool: str, action: str, arguments: Mapping[str, Any], *, command: str,
                      reported: str, succeeded: bool, action_id: str) -> ApplicationWrite | None:
    """Describe a call that changes records, or None for any other tool."""
    if tool not in _RECORD_WORDS:
        return None
    kinds = _TOOL_KINDS.get(tool)
    if kinds is None:
        if tool == "ui_control" and not action.endswith("_theme"):
            return None
        kind = (CREATE if re.match(r"add|create|fork", action)
                else DELETE if re.match(r"delete|truncate", action) else UPDATE)
        if tool in _DELETION_ONLY and kind != DELETE:
            return None
        kinds = frozenset({kind})
    events = arguments.get("events")
    return ApplicationWrite(
        tool, kinds, succeeded, action_id,
        call_details(command, reported),
        len(events) if isinstance(events, list) and events else 1,
    )


def call_details(command: str, reported: str) -> str:
    """What a statement about a call may quote: its arguments and the tool's own result."""
    try:
        # Without escapes, so that a quoted name compares as it was written.
        command = json.dumps(json.loads(command), ensure_ascii=False)
    except ValueError:
        pass
    return " ".join((command, reported)).casefold()


def supports_application_claim(writes: Iterable[ApplicationWrite], scope: str, original: str, *,
                               external: frozenset[str] | set[str] = frozenset(),
                               only_application_writes: bool = True) -> bool:
    """Whether successful operations of this turn show what the statement says.

    *external* names actions whose effect outside the app nobody verified.
    A statement that names no kind of record can only mean the app's records
    when nothing else was changed in the turn (*only_application_writes*).
    """
    verb = _VERB.search(scope)
    if verb is None:
        return False
    writes = list({write.action_id or index: write for index, write in enumerate(writes)}.values())
    kinds = _VERB_KINDS[verb.group().lower()]
    named = {write.tool for write in writes
             if re.search(rf"\b(?:{_RECORD_WORDS[write.tool]})\b", scope, re.I)}
    if named:
        writes = [write for write in writes if write.tool in named]
    elif not only_application_writes or _ELSEWHERE.search(scope) or _names_other_record(scope):
        return False
    matching = [write for write in writes if write.kinds & kinds]
    done = [write for write in matching if write.succeeded and write.action_id not in external]
    # A failed attempt that was corrected is fine. One that came last is not.
    if not done or matching[-1] is not done[-1]:
        return False
    quoted = [next(value for value in match.groups() if value) for match in _QUOTED.finditer(original)]
    if any(not any(value.casefold() in write.details for write in done) for value in quoted):
        return False
    return _stated_number(scope, {write.tool for write in done}) <= sum(write.records for write in done)


def _names_other_record(scope: str) -> bool:
    return any(re.search(rf"\b(?:{words})\b", scope, re.I) for words in _RECORD_WORDS.values())


def _stated_number(scope: str, tools: set[str]) -> int:
    words = "|".join(_RECORD_WORDS[tool] for tool in sorted(tools))
    match = re.search(rf"\b(\d+|{'|'.join(_NUMBERS)})\s+(?:[\w-]+\s+){{0,2}}?(?:{words})\b", scope, re.I)
    if match is None or not match.group().lower().endswith("s"):
        return 1
    value = match[1].lower()
    return _NUMBERS.get(value) or int(value)
