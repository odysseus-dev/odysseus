"""What the built-in email server reported about this turn's mail changes.

The server's own result text decides what the chat may say about a delete,
archive, move, read flag or send: done, partly done, not done, waiting for the
user, or unknown. Subjects and other mail content are never copied from it.
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, replace
from enum import Enum
from typing import Any, Iterable, Mapping

PREFIX = 'mcp__email__'


class MailState(str, Enum):
    CHANGED = 'changed'
    PARTIAL = 'partial'
    UNCHANGED = 'unchanged'
    WAITING = 'waiting'   # a send that the user still has to approve
    UNKNOWN = 'unknown'


@dataclass(frozen=True)
class MailOutcome:
    operation: str
    state: MailState
    changed: int = 0
    requested: int = 0
    targets: frozenset = frozenset()
    recipient: str = ''
    action_id: str = ''


_RESULTS = {
    'trash': 'moved to Trash', 'delete': 'permanently deleted', 'archive': 'archived', 'junk': 'moved to Junk',
    'inbox': 'moved back to the inbox', 'read': 'marked as read', 'unread': 'marked as unread',
}
_BULK_ACTIONS = {'archive': 'archive', 'junk': 'junk', 'unarchive': 'inbox', 'mark_read': 'read', 'mark_unread': 'unread'}
_DONE = re.compile(r'(?:Done — (\d+) email\(s\) |(?:Deleted|Archived|Marked|Moved) UID |Sent email to |Replied to UID )')
_LEFT = re.compile(r'Done — \d+ email\(s\) [^.]*\. (\d+) of the (\d+) requested were not ')
_SENT_TO_SOME = re.compile(r'Sent email to (\d+) of (\d+) recipients\b')
# Failures that the server reports before it changed or sent anything.
_NOTHING_DONE = re.compile(
    r'(?:Error:\s*)?(?:Failed to (?:delete|archive|unarchive|mark|move|fetch) |No matching UIDs |There are no unread emails |'
    r'The email was not sent\b|uid is required|uid and body are required|to, subject, and body are required|'
    r'MCP server not connected|Email account [^\n]{0,200} has no SMTP configured|No SMTP-capable email account |[^\n]{0,300}\bso nothing changed\b)', re.I)
_ADDRESS = re.compile(r'[\w.+-]+@[\w-]+(?:\.[\w-]+)+')


def _operation(tool: str, arguments: Mapping[str, Any]) -> str:
    action = str(arguments.get('action') or '')
    if tool in {'send_email', 'reply_to_email'}:
        return 'send'
    if tool == 'archive_email':
        return 'archive'
    if tool == 'mark_email_read':
        return 'read' if arguments.get('read', True) else 'unread'
    if tool == 'delete_email' or (tool == 'bulk_email' and action == 'delete'):
        return 'delete' if arguments.get('permanent') else 'trash'
    if tool == 'bulk_email' or (tool == 'manage_email_state' and action in {'mark_read', 'mark_unread', 'unarchive'}):
        return _BULK_ACTIONS.get(action, '')
    return ''


def mail_outcome(tool: str, arguments: Any, report: str, *, succeeded: bool, action_id: str = '') -> MailOutcome | None:
    """The outcome of one executed call, or None when it is not one of these mail changes."""
    if not tool.startswith(PREFIX) or not isinstance(arguments, Mapping):
        return None
    operation = _operation(tool.removeprefix(PREFIX), arguments)
    if not operation:
        return None
    place = (str(arguments.get('account') or ''), str(arguments.get('folder') or ''))
    recipient = ''
    if operation == 'send':
        selected = [str(arguments.get('to') or arguments.get('uid') or '')]
        recipient = selected[0] if _ADDRESS.fullmatch(selected[0]) else ''
        place = (str(arguments.get('subject') or ''), str(arguments.get('body') or ''))
    else:
        uids = arguments.get('uids')
        selected = [str(uid) for uid in (uids if isinstance(uids, (list, tuple)) else [arguments.get('uid')]) if uid]
    outcome = MailOutcome(operation, MailState.UNKNOWN, 0, len(set(selected)),
                          frozenset((*place, uid) for uid in selected), recipient, action_id)
    report = str(report or '').strip()
    if succeeded and operation == 'send' and report.startswith('Draft staged for approval'):
        return replace(outcome, state=MailState.WAITING)
    done = _DONE.match(report) if succeeded else None
    if done:
        changed = int(done[1] or 1)
        rest = _LEFT.match(report) if done[1] else None
        if rest:
            return replace(outcome, state=MailState.PARTIAL, changed=changed, requested=int(rest[2]))
        some = _SENT_TO_SOME.match(report)
        if some:
            return replace(outcome, state=MailState.PARTIAL, changed=int(some[1]), requested=int(some[2]))
        return replace(outcome, state=MailState.CHANGED, changed=changed, requested=changed)
    if _NOTHING_DONE.match(report):
        return replace(outcome, state=MailState.UNCHANGED)
    return outcome


def _emails(count: int) -> str:
    return f'{count} email' if count == 1 else f'{count} emails'


def _fact(outcome: MailOutcome) -> str:
    state, changed, requested = outcome.state, outcome.changed, outcome.requested
    if outcome.operation == 'send':
        email = 'The email' + (f' to {outcome.recipient}' if outcome.recipient else '')
        return {
            MailState.CHANGED: f'{email} was sent.',
            MailState.PARTIAL: f'The email was sent to {changed} of {requested} recipients. '
                               'The mail server did not accept the others.',
            MailState.UNCHANGED: f'{email} was not sent.',
            MailState.WAITING: f'{email} is waiting for your approval. It has not been sent yet.',
            MailState.UNKNOWN: f'It is not known whether {email[0].lower() + email[1:]} was sent. Check your Sent folder '
                               'first, because sending it again could deliver it twice.',
        }[state]
    result = _RESULTS[outcome.operation]
    if state is MailState.CHANGED:
        return f"{_emails(changed)} {'was' if changed == 1 else 'were'} {result}."
    if state is MailState.PARTIAL:
        return f"{changed} of {requested} emails {'was' if changed == 1 else 'were'} {result}. The rest was not changed."
    if state is MailState.UNCHANGED:
        return f"{'The email was not' if requested == 1 else 'No emails were'} {result}."
    return (f"It is not known whether the {'email was' if requested == 1 else 'emails were'} {result}. "
            'Check the mailbox first.')


_VERB = re.compile(
    r'\b(?:(permanently\s+)?(deleted|removed)|(trashed|archived|sent|replied|moved)|marked\b[^.;!?\n]{0,60}?\b(?:as\s+)?(read|unread))\b', re.I)
# A past action of the assistant, or the resulting state of the emails.
_REPORT = re.compile(
    r"(?:^\W*(?:(?:all\s+)?done\W+)?(?:successfully\s+)?|\b(?:I|we)(?:['’]ve|\s+have)?\s+(?:\w+ly\s+|just\s+|now\s+|also\s+)*|"
    r"\b(?:and|then|also)\s+(?:successfully\s+)?|"
    r"\b(?:e-?mails?|mails?|messages?|repl(?:y|ies)|they|it|all|both|them|\d+)\b[^.;!?\n]{0,80}?)$", re.I)
_HEDGED = re.compile(
    r"\b(?:if|when|whenever|unless|until|can|could|may|might|should|would|will|must|whether|shall|to\s+be)\b", re.I)
_DENIED = re.compile(r"\b(?:not|never|no|none|nothing|unable|failed)\b|n['’]t\b", re.I)
_NO_SUBJECT = re.compile(r"\b(?:no|none|nothing)\b", re.I)
_NO_CHANGE = re.compile(
    r"\W*(?:so\s+)?(?:no\s+(?:changes?|emails?|messages?)\s+(?:was|were|have\s+been|has\s+been)\s+(?:made|changed|touched)|"
    r"nothing\s+(?:was|has\s+been|has|got)\s*(?:changed|done|happened)?|"
    r"that\s+did\s+not\s+run,\s+so\s+nothing\s+was\s+changed)\W*", re.I)
_REPEAT = re.compile(
    r"\b(?:re-?send|retry)\b|\b(?:try|send|sending|delete|deleting|archive|archiving|move|moving|do|repeat)\b"
    r"[^.;!?\n]{0,40}\b(?:again|once\s+more)\b", re.I)
_CAUTION = re.compile(r"\b(?:not|never|avoid|before|twice|first)\b|n['’]t\b", re.I)
_MAIL_WORD = re.compile(r"\b(?:e-?mails?|mails?|messages?|repl(?:y|ies)|inbox|trash|junk|spam)\b", re.I)
_OTHER_RECORD = re.compile(
    r"\b(?:notes?|events?|meetings?|appointments?|calendar|tasks?|reminders?|contacts?|documents?|drafts?|files?|folders?|"
    r"memory|memories|chats?|images?|photos?)\b", re.I)
_WORDS = ('zero', 'one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight', 'nine', 'ten')
_COUNT = re.compile(
    rf"\b(\d+|{'|'.join(_WORDS)})\s+(?:of\s+(?:the\s+|your\s+)?(?:\d+|{'|'.join(_WORDS)})\b|"
    r"(?:[\w'’&-]+\s+){0,4}?(?:e-?mails?|mails?|messages?)\b|(?=(?:was|were|have|has)\b))", re.I)


class MailReport:
    """The mail changes of one turn, and what an answer may say about them."""

    def __init__(self, outcomes: Iterable[MailOutcome] = (), *, changed_elsewhere: bool = False) -> None:
        outcomes = list(outcomes)
        self.changed_elsewhere = changed_elsewhere
        # A later success for the same emails settles an earlier refusal.
        self.outcomes = [
            item for index, item in enumerate(outcomes)
            if not (item.state is MailState.UNCHANGED and item.targets and any(
                later.operation == item.operation and later.state is MailState.CHANGED and item.targets <= later.targets
                for later in outcomes[index + 1:]))]

    def __bool__(self) -> bool:
        return bool(self.outcomes)

    @property
    def something_done(self) -> bool:
        """A change was made, or a send now waits for the user."""
        return any(item.state in {MailState.CHANGED, MailState.PARTIAL, MailState.WAITING} for item in self.outcomes)

    def facts(self) -> str:
        """Everything that is known, in order. Equal changes are counted together."""
        totals = Counter()
        for item in self.outcomes:
            if item.state is MailState.CHANGED and item.operation != 'send':
                totals[item.operation] += item.changed
        facts = []
        for item in self.outcomes:
            if item.operation in totals and item.state is MailState.CHANGED:
                item = replace(item, changed=totals[item.operation])
            facts.append(_fact(item))
        return ' '.join(dict.fromkeys(facts))

    def notices(self) -> tuple[str, ...]:
        """What the user has to know whatever the model wrote."""
        return tuple(dict.fromkeys(_fact(item) for item in self.outcomes if item.state in {
            MailState.PARTIAL, MailState.UNCHANGED, MailState.UNKNOWN}))

    def verdict(self, statement: str) -> bool | None:
        """True if the outcomes show what a statement says, False if they do not, None if it is not about them."""
        if self.changed_elsewhere and _OTHER_RECORD.search(statement) and not _MAIL_WORD.search(statement):
            return None
        states = {item.state for item in self.outcomes}
        unknown = MailState.UNKNOWN in states
        if _NO_CHANGE.fullmatch(statement) and states - {MailState.UNCHANGED, MailState.WAITING}:
            return False
        if unknown and _REPEAT.search(statement) and not _CAUTION.search(statement):
            return False
        supported = None
        for verb in _VERB.finditer(statement):
            before = statement[:verb.start()]
            if _HEDGED.search(before):
                continue
            matching = self._named(verb)
            if _DENIED.search(before):
                # "The email was not sent" is as wrong as "sent" when nobody knows.
                if any(item.state is MailState.UNKNOWN for item in matching) or (
                        matching and all(item.state is MailState.CHANGED for item in matching)
                        and (matching[0].operation == 'send' or _NO_SUBJECT.search(before))):
                    return False
                continue
            if not _REPORT.search(before):
                continue
            if not matching or not self._shown(matching, statement):
                return False
            supported = True
        return supported

    def _named(self, verb: re.Match[str]) -> list[MailOutcome]:
        permanently, deleted, other, flag = verb.groups()
        word = (deleted or other or '').lower()
        rest = verb.string[verb.end():]
        if permanently:
            names = {'delete'}
        elif deleted or word == 'trashed':
            names = {'trash', 'delete'}
        elif word == 'moved':
            places = [(name, place) for name, place in (
                ('trash', r'\b(?:trash|bin)\b'), ('junk', r'\b(?:junk|spam)\b'), ('archive', r'\barchive\b'),
                ('inbox', r'\binbox\b')) if re.search(place, rest, re.I)]
            names = {name for name, _ in places} or {'trash', 'junk', 'archive', 'inbox'}
        elif flag:
            names = {flag.lower()}
        else:
            names = {'archived': {'archive'}, 'sent': {'send'}, 'replied': {'send'}}[word]
            if word == 'sent' and re.search(r'\bto\s+(?:the\s+)?(?:trash|junk|spam)\b', rest, re.I):
                names = {'trash', 'junk'}
        return [item for item in self.outcomes if item.operation in names]

    @staticmethod
    def _shown(matching: list[MailOutcome], statement: str) -> bool:
        clean = all(item.state is MailState.CHANGED for item in matching)
        if matching[0].operation == 'send':
            # One unnamed "I sent it" cannot stand for a second email that did not go out.
            return clean
        if any(item.state is MailState.UNKNOWN for item in matching):
            return False
        count = _COUNT.search(statement)
        if count is None:
            return clean
        number = int(count[1]) if count[1].isdigit() else _WORDS.index(count[1].lower())
        return number in {sum(item.changed for item in matching), *(item.changed for item in matching)} and number > 0
