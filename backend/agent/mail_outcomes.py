"""What the built-in email server reported about this turn's mail changes.

The server's own result text decides what the chat may say about a delete,
archive, move, read flag, draft or send: done, partly done, not done, waiting for the
user, or unknown. Subjects and other mail content are never copied from it.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from enum import Enum
from typing import Any, Iterable, Mapping

from backend.agent.capabilities import EMAIL_DRAFT_TOOLS

PREFIX = 'mcp__email__'
SEND_TOOLS = frozenset({'send_email', 'reply_to_email'})
SEND_AFTER_UNKNOWN = (
    'An earlier email in this turn may already have arrived, so this one was not sent. Do not send it in any other way. '
    'Tell the user that the result is unknown and to check the Sent folder first.')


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
    people: frozenset = frozenset()
    action_id: str = ''
    in_place: bool = False   # a move from a folder to the same folder
    no_account: bool = False   # refused before any mailbox was chosen
    refused: bool = False   # the app did not run it
    no_such_email: bool = False   # refused because nothing that was asked for has this UID
    reply: bool = False   # an answer to an email, whose recipient only the server knows
    subject: str = ''   # of an email to send, without "Re:"
    answers: bool = False   # whether its subject has one
    parts: tuple[int, ...] = ()   # what each call changed, when several were added up
    rest_unchanged: bool = True   # False once a later call changed more


_RESULTS = {
    'trash': 'moved to Trash', 'delete': 'permanently deleted', 'archive': 'archived', 'junk': 'moved to Junk',
    'inbox': 'moved back to the inbox', 'read': 'marked as read', 'unread': 'marked as unread',
}
_BULK_ACTIONS = {'archive': 'archive', 'junk': 'junk', 'unarchive': 'inbox', 'mark_read': 'read', 'mark_unread': 'unread'}
# The last part of a folder name, as in "[Gmail]/Trash" or "INBOX.Trash".
_FOLDERS = {
    'trash': re.compile(r'(?:.*[/.])?(?:trash|bin|deleted (?:items|messages))', re.I),
    'archive': re.compile(r'(?:.*[/.])?(?:archives?|all mail)', re.I),
    'junk': re.compile(r'(?:.*[/.])?(?:junk|spam)', re.I),
    'inbox': re.compile(r'inbox', re.I),
}
_DONE = re.compile(r'(?:Done — (\d+) email\(s\) |(?:Deleted|Permanently deleted|Archived|Marked|Moved) UID |Sent email to |Replied to UID )')
_LEFT = re.compile(r'Done — \d+ email\(s\) [^.]*\. (\d+) of the (\d+) requested were not ')
_SENT_TO_SOME = re.compile(r'Sent email to (\d+) of (\d+) recipients\b')
# Failures that the server reports before it changed or sent anything.
_NO_ACCOUNT = re.compile(
    r'(?:Error:\s*)*(?:Email account not found for selector |No email account is configured |'
    r'email MCP requires an authenticated owner )', re.I)
_NOTHING_DONE = re.compile(
    r'(?:Error:\s*)?(?:Failed to (?:delete|archive|unarchive|mark|move|fetch) |No matching UIDs |There are no unread emails |'
    r'The email was not sent\b|uid is required|uid and body are required|to, subject, and body are required|'
    r'MCP server not connected|Failed to stash draft: |Pending-email storage unavailable|Email account [^\n]{0,200} has no SMTP configured|No SMTP-capable email account |[^\n]{0,300}\bso nothing changed\b)', re.I)
# Refusals that say the call named the wrong thing, not that an email the user meant was left alone.
_NO_SUCH_EMAIL = re.compile(
    r'was not (?:returned by|in) a successful email result|must be an exact identifier|does not match the email', re.I)
_DRAFTED = re.compile(r'Created Odysseus (?:email|reply) draft |Generated AI reply and created ')
_ADDRESS = re.compile(r'[\w.+-]+@[\w-]+(?:\.[\w-]+)+')


# "Replied to UID 42: 'Re: Budget' → ['boss@example.com']". Only the last arrow is the server's own.
_REPLIED = re.compile(r"Replied to UID \d+: '(.*)' → ([^→]*)$", re.S)
_RE = re.compile(r'\s*re:\s*', re.I)


def _subject(text: str) -> str:
    return _RE.sub('', text, count=1).strip().casefold() if _RE.match(text) else text.strip().casefold()


def _operation(tool: str, arguments: Mapping[str, Any]) -> str:
    action = str(arguments.get('action') or '')
    if tool in SEND_TOOLS:
        return 'send'
    if tool in EMAIL_DRAFT_TOOLS:
        return 'draft'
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
    place = (str(arguments.get('account') or '').strip().casefold(), str(arguments.get('folder') or ''))
    recipient = ''
    if operation in {'send', 'draft'}:
        selected = [str(arguments.get('to') or arguments.get('uid') or '')]
        recipient = selected[0] if _ADDRESS.fullmatch(selected[0]) else ''
        place = (str(arguments.get('subject') or ''), str(arguments.get('body') or ''))
    else:
        uids = arguments.get('uids')
        selected = [str(uid) for uid in (uids if isinstance(uids, (list, tuple)) else [arguments.get('uid')]) if uid]
    in_place = operation in _FOLDERS and bool(_FOLDERS[operation].fullmatch(place[1].strip()))
    if operation not in {'send', 'draft'}:
        # The server's own default when no folder is given.
        place = (place[0], place[1].strip().casefold() or ('archive' if operation == 'inbox' else 'inbox'))
    outcome = MailOutcome(operation, MailState.UNKNOWN, 0, len(set(selected)),
                          frozenset((*place, uid) for uid in selected), recipient,
                          frozenset(address.casefold() for address in _ADDRESS.findall(str(arguments.get('to') or ''))),
                          action_id, in_place, reply=tool == PREFIX + 'reply_to_email',
                          subject=_subject(place[0]) if operation == 'send' else '',
                          answers=operation == 'send' and _RE.match(place[0]) is not None)
    report = str(report or '').strip()
    answered = _REPLIED.match(report) if succeeded and outcome.reply else None
    if answered:
        outcome = replace(outcome, subject=_subject(answered[1]), people=frozenset(
            address.casefold() for address in _ADDRESS.findall(answered[2])))
    if operation == 'draft':
        if succeeded and _DRAFTED.match(report):
            return replace(outcome, state=MailState.CHANGED, changed=1, requested=1)
        return replace(outcome, state=MailState.UNCHANGED) if report.startswith('Error:') else outcome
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
    if _NO_ACCOUNT.match(report):
        return replace(outcome, state=MailState.UNCHANGED, no_account=True)
    if _NOTHING_DONE.match(report):
        return replace(outcome, state=MailState.UNCHANGED)
    return outcome


_CHANGE_VERB = (r"(?:delete|remove|trash|bin|archive|move|send|reply|forward|mark)\b"
                r"(?!\s*\?|\s+(?:was|is|done)\b|[^.!?\n]*\b(?:went|worked|arrived)\b)")
_POLITE = (r"(?:(?:please|yes|yeah|yep|ok(?:ay)?|sure|no|hi|hello|hey|ajax|now|then|so|just|also|go\s+ahead\s+and|"
           r"(?:can|could|would|will)\s+you|i(?:['’]d\s+like|\s+want|\s+need|\s+would\s+like)(?:\s+you)?\s+to)\b[\s,.!:;—–-]*)*")
# An order starts with its verb, or adds it to something else. "Tell me if my reply went out" is none.
_ORDERS_CHANGE = re.compile(rf"\W*{_POLITE}{_CHANGE_VERB}", re.I)
_NEXT_ORDER = re.compile(rf"[;.:?!]\s+{_POLITE}{_CHANGE_VERB}", re.I)
_ALSO_ORDERS = re.compile(rf"(?:\b(?:and|then)|,)\s+{_POLITE}{_CHANGE_VERB}", re.I)
_ASKS_BACK = re.compile(
    rf"\W*{_POLITE}(?:did|do|does|have|has|had|were|was|is|are|which|what|when|where|who|why|how)\b", re.I)
_LOOKS_UP = re.compile(
    rf"\W*{_POLITE}(?:show|list|find|search|count|read|summari[sz]e|tell\s+me|let\s+me\s+know|check|confirm|verify|see|look)\b",
    re.I)


def mail_request(text: str) -> str:
    """'change' for an order to change or send mail, 'question' for a request to look something up, else ''."""
    text = str(text or '')
    asks_back = _ASKS_BACK.match(text)
    if _ORDERS_CHANGE.match(text) or _NEXT_ORDER.search(text) or (not asks_back and _ALSO_ORDERS.search(text)):
        return 'change'
    return 'question' if asks_back or _LOOKS_UP.match(text) else ''


def refused_mail_change(tool: str, arguments: Any, reason: str) -> MailOutcome | None:
    """A mail change that the app refused to run. Only a false claim brings it up."""
    tool = tool if '__' in tool else PREFIX + tool
    outcome = mail_outcome(tool, arguments, '', succeeded=False)
    return outcome and replace(outcome, state=MailState.UNCHANGED, refused=True,
                               no_such_email=not outcome.targets or _NO_SUCH_EMAIL.search(reason) is not None)


# Said when the app ran nothing. An earlier request may have made the change, so it speaks only of this one.
_HERE = 'for this request'


def _emails(count: int) -> str:
    return f'{count} email' if count == 1 else f'{count} emails'


def _fact(outcome: MailOutcome) -> str:
    state, changed, requested = outcome.state, outcome.changed, outcome.requested
    if outcome.operation == 'draft':
        to = f' to {outcome.recipient}' if outcome.recipient else ''
        return {MailState.CHANGED: f'A draft{to} was saved. It has not been sent.',
                MailState.UNCHANGED: f'No draft was saved {_HERE}.' if outcome.refused else 'The draft was not saved.'}.get(state, 'It is not known whether the draft was saved.')
    if outcome.operation == 'send':
        noun = 'reply' if outcome.reply else 'email'
        to = f' to {outcome.recipient}' if outcome.recipient else ''
        email = f'The {noun}{to}'
        if outcome.refused:
            return f'No {noun}{to} was sent {_HERE}.'
        return {
            MailState.CHANGED: f'{email} was sent.',
            MailState.PARTIAL: f'The {noun} was sent to {changed} of {requested} recipients. '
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
        return f"{changed} of {requested} emails {'was' if changed == 1 else 'were'} {result}." + (
            ' The rest was not changed.' if outcome.rest_unchanged else '')
    if outcome.refused:
        return f'No emails were {result} {_HERE}.'
    if state is MailState.UNCHANGED:
        return f"{'The email was not' if requested == 1 else 'No emails were'} {result}."
    return (f"It is not known whether the {'email was' if requested == 1 else 'emails were'} {result}. "
            'Check the mailbox first.')


_TO = r'(?: to [\w.+-]+@[\w.-]+)?'
_RESULT = '(?:' + '|'.join(_RESULTS.values()) + ')'
_FACT = (
    rf'(?:No draft was saved {_HERE}\.|No (?:email|reply){_TO} was sent {_HERE}\.|'
    rf'No emails were {_RESULT} {_HERE}\.|A draft{_TO} was saved\. It has not been sent\.|The draft was not saved\.|'
    r'It is not known whether the draft was saved\.|'
    rf'The (?:email|reply){_TO} was (?:not )?sent\.|'
    r'The (?:email|reply) was sent to \d+ of \d+ recipients\. The mail server did not accept the others\.|'
    rf'The (?:email|reply){_TO} is waiting for your approval\. It has not been sent yet\.|'
    rf'It is not known whether the (?:email|reply){_TO} was sent\. Check your Sent folder first, '
    r'because sending it again could deliver it twice\.|'
    rf'\d+ emails? (?:was|were) {_RESULT}\.|'
    rf'\d+ of \d+ emails (?:was|were) {_RESULT}\.(?: The rest was not changed\.)?|'
    rf'(?:The email was not|No emails were) {_RESULT}\.|'
    rf'It is not known whether the emails? (?:was|were) {_RESULT}\. Check the mailbox first\.)')
_NOTE = re.compile(rf'(?:{_FACT}(?: |$))*(?:External operation\b.*)?')


def is_outcome_note(line: str) -> bool:
    """Whether a line holds only what the app itself writes below an answer."""
    return bool(line.strip()) and _NOTE.fullmatch(line.strip()) is not None


def send_result_unknown(events: Iterable[Mapping[str, Any]]) -> bool:
    """Whether an email of this run may have been sent without a confirmation."""
    for event in events:
        if event.get('execution_attempted') is False or str(event.get('tool') or '').removeprefix(PREFIX) not in SEND_TOOLS:
            continue
        try:
            arguments = json.loads(str(event.get('command') or ''))
        except ValueError:
            continue
        outcome = mail_outcome(str(event['tool']), arguments, str(event.get('reported') or ''),
                               succeeded=event.get('operation_success') is True)
        if outcome is not None and outcome.state is MailState.UNKNOWN:
            return True
    return False


_VERB = re.compile(
    r'\b(?:(permanently\s+)?(deleted|removed)|(trashed|archived|sent|replied|moved|created|saved|drafted|prepared|wrote|written)|marked\b[^.;!?\n]{0,60}?\b(?:as\s+)?(read|unread))\b', re.I)
# A past action of the assistant, or the resulting state of the emails.
_REPORT = re.compile(
    r"(?:^\W*(?:(?:all\s+)?done\W+)?(?:successfully\s+)?|\b(?:I|we)(?:['’]ve|\s+have)?\s+(?:\w+ly\s+|just\s+|now\s+|also\s+)*|"
    r"\b(?:and|then|also)\s+(?:successfully\s+)?|"
    r"\b(?:e-?mails?|mails?|messages?|repl(?:y|ies)|drafts?|they|it|all|both|them|\d+)\b[^.;!?\n]{0,80}?)$", re.I)
# What is left of '"Offers" and "Statement" have been moved' once the quoted subjects are blanked.
_QUOTED_SUBJECTS = re.compile(
    r"^\W*(?:(?:all\s+)?done\W+)?(?:and\W+)?(?:have|has|was|were)\s+(?:(?:\w+ly|now|all|both)\s+)?(?:been\s+)?(?:\w+ly\s+)?$", re.I)
_HEDGED = re.compile(
    r"\b(?:if|when|whenever|unless|until|can|could|may|might|should|would|will|must|whether|shall|to\s+be)\b", re.I)
# When or by whom a described email was sent, as in "The invoice email was sent on Monday". "Sent from your
# account" or "sent on your behalf" says nothing of the kind.
_WEEKDAY = r"(?:mon|tues?|wed(?:nes)?|thu(?:rs)?|fri|sat(?:ur)?|sun)(?:day)?\b"
_MONTH = (r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|"
          r"nov(?:ember)?|dec(?:ember)?)\b")
_DATE = (rf"(?:{_WEEKDAY}|yesterday\b|last\s+(?:night|week|month|year|{_WEEKDAY})|in\s+{_MONTH}|{_MONTH}\.?\s+\d|"
         rf"\d{{1,2}}(?:st|nd|rd|th)?\s+(?:of\s+)?{_MONTH}|\d{{4}}-\d\d-\d\d|\d{{1,2}}[/.]\d{{1,2}}[/.]\d{{2,4}})")
_NOT_A_SENDER = rf"(?:me|us|you|your|my|our|the|ajax|odysseus|{_WEEKDAY}|{_MONTH})\b"
_RECEIVED = re.compile(
    rf":?\s+(?:from\s+(?!{_NOT_A_SENDER})[^.;!?\n]{{1,40}}?\s+)?(?:at\s+\d{{1,2}}(?:[:.]\d\d)?\s*(?:[ap]m|utc)?,?\s+)?"
    rf"(?:on\s+)?(?:the\s+)?{_DATE}|"
    rf"\s+by\s+(?!{_NOT_A_SENDER})(?:(?-i:[A-Z])|[\w.+-]+@)", re.I)
# "was sent", "Budget meeting email: sent", or the "Sent:" line of a described email.
_DESCRIBED_SENT = re.compile(r"\b(?:(?:was|were)\s+|(?:e-?mail|message)\s*[:–—-]?\s*)sent\b|^\W*sent(?=:)", re.I)
# "The email to Bob was sent on Friday" is what the assistant would say of its own email.
_TO_SOMEONE = re.compile(
    r"\b(?:(?:e-?mail|message|reply)|sent\b[^.;!?\n]{0,60}?)\s+to\s+(?:(?-i:[A-Z])|[\w.+-]+@)", re.I)
_ACTIVE = re.compile(r"\b(?:I|we)(?:['’]ve)?\b[^.;!?\n]*$", re.I)
_DENIAL = r"(?:\b(?:not|never|failed\s+to|unable\s+to|cannot)\b|n['’]t\b)[^.;!?\n]{0,30}"
_NOT_SENT = re.compile(
    _DENIAL + r"\b(?:sen[dt]|deliver(?:ed)?|go(?:ne)?\s+(?:out|through))\b|"
    r"\b(?:send|sending|delivery)\b[^.;!?\n]{0,30}\bfailed\b", re.I)
_NOT_MOVED = re.compile(_DENIAL + r"\b(?:deleted?|archived?|moved?)\b", re.I)
_ARRIVED = re.compile(r"\b(?:delivered|(?:gone|went)\s+out|on\s+(?:its|the)\s+way)\b", re.I)
_ADVICE = re.compile(r"\W*(?:please\s+)?(?:do\s+not|don['’]t)\b", re.I)
# "The three emails are now in your Trash" says the same as "were moved to Trash".
_NOW_IN = re.compile(r"(?:\b(?:is|are)|['’](?:s|re))\s+(?:(?:all|both|now)\s+)*in\s+(?:your\s+|the\s+)?(trash|archive|junk|spam)\b", re.I)
_DRAFT_WORD = re.compile(r"\bdraft(?:s|ed)?\b", re.I)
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
# A bare success, and words that place a change before this turn.
_BARE_DONE = re.compile(r"\W*(?:(?:it['’]?s|that['’]?s|all|is)\s+)*(?:done|completed?|success(?:ful)?|all\s+set)\W*", re.I)
_BEFORE_NOW = re.compile(
    rf"\b(?:already|earlier|previously|before|ago)\b|\b{_DATE}|\byou(?:['’]ve|\s+have|\s+had)?\s+{_VERB.pattern}", re.I)
_WORDS = ('zero', 'one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight', 'nine', 'ten')
_COUNT = re.compile(
    rf"\b(\d+|{'|'.join(_WORDS)})\s+(?:of\s+(?:the\s+|your\s+)?(?:\d+|{'|'.join(_WORDS)})\b|"
    r"(?:[\w'’&-]+\s+){0,4}?(?:e-?mails?|mails?|messages?)\b)|"
    # "3 were moved", but not "Weekly Deals 3 was moved".
    rf"(?:^\W*|\b(?:all|the|these|those)\s+)(\d+|{'|'.join(_WORDS)})\s+(?:was|were|have|has)\b", re.I)


def _same_account(one: str, other: str) -> bool:
    """Whether two names mean one account, as "Home" or "me@example.com" and "Home <me@example.com>" do."""
    def names(label: str) -> set[str]:
        return {label, *(part.strip() for part in re.split(r'[<>]', label) if part.strip())}
    return one == other or bool(one and other and (one in names(other) or other in names(one)))


def _same_place(one: tuple[str, str], other: tuple[str, str]) -> bool:
    """Whether two calls may mean the same mailbox folder. No account means the default one."""
    return one[1] == other[1] and (not one[0] or not other[0] or _same_account(one[0], other[0]))


def _same_answer(one: MailOutcome, other: MailOutcome) -> bool:
    """Whether one of two sends is a reply and the other the same answer, written as a new email."""
    if one.reply == other.reply or (one.people and other.people and not one.people & other.people):
        return False
    email, reply = (other, one) if one.reply else (one, other)
    return email.answers or bool(reply.subject and email.subject == reply.subject)


@dataclass
class _Batch:
    """Emails of one folder that one or more calls were about."""
    place: tuple[str, str]
    uids: set
    changed: int
    requested: int

    def add(self, item: MailOutcome, place: tuple[str, str], uids: set) -> bool:
        """Add a later call about the same emails, or leave it for a batch of its own."""
        common = len(uids & self.uids)
        if not common or not _same_place(place, self.place):
            return False
        # UIDs repeat across accounts, so an unnamed account only matches for what was left over.
        if not _same_account(place[0], self.place[0]) and not (uids <= self.uids and item.changed <= self.requested - self.changed):
            return False
        self.uids |= uids
        self.requested = len(self.uids)
        # A moved email has left the folder, but a read flag can be set twice.
        again = min(common, self.changed, item.changed) if item.operation in {'read', 'unread'} else 0
        self.changed = min(self.changed + item.changed - again, self.requested)
        return True


def _added_up(calls: list[MailOutcome]) -> list[MailOutcome]:
    """One outcome for everything a turn did with one action, and one more if a result is unknown."""
    def selected(item: MailOutcome) -> tuple[tuple[str, str], set]:
        places = {target[:2] for target in item.targets}
        return (places.pop() if places else ('', '')), {target[2] for target in item.targets}

    done = [item for item in calls if item.state in {MailState.CHANGED, MailState.PARTIAL}]
    batches: list[_Batch] = []
    for item in done:
        place, uids = selected(item)
        if not any(batch.add(item, place, uids) for batch in batches):
            batches.append(_Batch(place, uids, item.changed, max(item.requested, item.changed)))

    def covered(item: MailOutcome, by: list[tuple[tuple[str, str], set]]) -> set:
        place, uids = selected(item)
        return {uid for uid in uids if any(
            uid in others and (_same_place(place, where) or (item.no_account and place[1] == where[1]))
            for where, others in by)}

    complete = [(batch.place, batch.uids) for batch in batches if batch.changed == batch.requested]
    unknown = [item for item in calls if item.state is MailState.UNKNOWN
               and not (item.targets and len(covered(item, complete)) == len(item.targets))]
    known = [(batch.place, batch.uids) for batch in batches] + [selected(item) for item in unknown]
    refused, failed = set(), []
    for item in calls:
        if item.state is MailState.UNCHANGED:
            place, uids = selected(item)
            left = uids - covered(item, known)
            if left or not uids:
                failed.append(item)
                refused |= {(*place, uid) for uid in left}
    changed = sum(batch.changed for batch in batches)
    requested = sum(batch.requested for batch in batches) + len(refused)
    result = []
    if done:
        short = [index for index, item in enumerate(calls) if item.state is MailState.PARTIAL or item in failed]
        later = any(item in done for item in calls[short[0] + 1:]) if short else False
        result.append(replace(
            done[0], state=MailState.CHANGED if changed == requested else MailState.PARTIAL, changed=changed,
            requested=requested, parts=tuple(item.changed for item in done), rest_unchanged=not later and not unknown))
    elif failed and not unknown:
        result.append(replace(failed[0], requested=len(refused)))
    if unknown:
        targets = frozenset().union(*(item.targets for item in unknown))
        result.append(replace(unknown[0], requested=len(targets), targets=targets))
    return result


def _reports(before: str, verb: re.Match[str]) -> bool:
    """Whether a verb reports a change, going by what stands before it."""
    return bool(_REPORT.search(before) or (
        (verb[3] or '').lower() not in {'sent', 'replied'} and _QUOTED_SUBJECTS.search(before)))


class MailReport:
    """The mail changes of one turn, and what an answer may say about them."""

    def __init__(self, outcomes: Iterable[MailOutcome] = (), *, changed_elsewhere: bool = False,
                 mail_was_read: bool = False, request: str = '') -> None:
        calls = list(outcomes)
        written = any(item.operation in {'send', 'draft'} for item in calls)
        self.changed_elsewhere = changed_elsewhere
        # Only then can an answer describe an email that someone else sent. A turn that wrote one may mean its own.
        self.mail_was_read = mail_was_read and not written
        # Nothing was changed although the user asked for something.
        self.untouched = request == 'change' and mail_was_read and not calls and not changed_elsewhere
        # What was carried out, and the same with the refused calls that a claim could be about.
        self.outcomes = self._settled([item for item in calls if not item.refused])
        self.tried = self._settled([item for index, item in enumerate(calls)
                                    if not item.refused or (
                                        request != 'question' and self._left_undone(index, item, calls))])

    @staticmethod
    def _left_undone(index: int, item: MailOutcome, calls: list[MailOutcome]) -> bool:
        """Whether a refused change was not replaced by another call."""
        ran = [(position, other) for position, other in enumerate(calls) if not other.refused]
        if item.operation == 'draft':
            return not any(other.operation in {'send', 'draft'} for _, other in ran)
        same = [(position, other) for position, other in ran if other.operation == item.operation]
        if item.operation == 'send':
            reached = frozenset().union(*(other.people for _, other in same))
            # A reply that did not go through does not say whom it was for.
            return not same or (bool(item.people - reached) and all(
                other.people and other.state is not MailState.UNKNOWN for _, other in same))
        if item.no_such_email:
            return not any(other.state in {MailState.CHANGED, MailState.PARTIAL} for _, other in same)
        # A later call for the same mailbox is the corrected selection.
        places = {target[:2] for target in item.targets}
        return not any(position > index and _same_place(place, target[:2])
                       for position, other in same for target in other.targets for place in places)

    @staticmethod
    def _settled(outcomes: list[MailOutcome]) -> list[MailOutcome]:
        """The outcomes that count, with every move, archive or flag added up."""
        sends = [item for item in outcomes if item.operation == 'send']
        # A move to the folder that the emails are in already says nothing new.
        counted = {item.operation for item in outcomes if not item.in_place}
        kept = []
        for item in outcomes:
            if item.in_place and item.operation in counted:
                continue
            if item.in_place:
                counted.add(item.operation)
            kept.append(item)
        outcomes = kept
        # A draft is not worth a word once an email to the same people was sent, or may have been.
        outcomes = [item for item in outcomes if item.operation != 'draft' or not any(
            item.people & send.people or not (item.people and send.people) for send in sends)]

        # A success settles a failure for the same email before or after it. A later try, whatever came of it, also
        # settles an earlier wording, and an unknown one every earlier failure for the same people.
        def settled(index: int, item: MailOutcome) -> bool:
            if item.state is not MailState.UNCHANGED or not item.targets:
                return False
            wording = {(target[0], target[2]) for target in item.targets}
            for position, other in enumerate(outcomes):
                if other.operation != item.operation or other.state is MailState.UNCHANGED:
                    continue
                if other.state is MailState.CHANGED and item.targets <= other.targets:
                    return True
                if position > index and item.operation == 'send' and (
                        _same_answer(item, other) or wording == {(target[0], target[2]) for target in other.targets}
                        or (other.state is MailState.UNKNOWN and bool(item.people) and item.people <= other.people)):
                    return True
            return False

        result: list[MailOutcome] = []
        added = set()
        for index, item in enumerate(outcomes):
            if item.operation in {'send', 'draft'}:
                if not settled(index, item):
                    result.append(item)
            elif item.operation not in added:
                added.add(item.operation)
                result += _added_up([other for other in outcomes if other.operation == item.operation])
        return result

    def __bool__(self) -> bool:
        return bool(self.tried)

    def for_claims(self, statements: Iterable[str]) -> MailReport:
        """This report, with what an answer claims although the turn only read mail."""
        if not self.untouched:
            return self
        for statement in statements:
            statement = re.sub(r'[*_]{2,}', '', statement)
            if _BEFORE_NOW.search(statement) or (_OTHER_RECORD.search(statement) and not _MAIL_WORD.search(statement)):
                continue
            for verb in _VERB.finditer(statement):
                before = statement[:verb.start()]
                names = self._operations_of(verb)
                if (names and not _HEDGED.search(before) and not _DENIED.search(before) and _reports(before, verb)
                        and not self._described(statement, verb)):
                    name = next(name for name in ('trash', *_RESULTS, 'send') if name in names)
                    self.tried.append(MailOutcome(name, MailState.UNCHANGED, refused=True))
                    self.untouched = False
                    return self
        return self

    @property
    def something_done(self) -> bool:
        """A change was made, or a draft or send now waits for the user."""
        return any(item.state in {MailState.CHANGED, MailState.PARTIAL, MailState.WAITING} for item in self.outcomes)

    def facts(self) -> str:
        """Everything that is known, in order, with one sentence for each action."""
        return ' '.join(dict.fromkeys(_fact(item) for item in self.tried))

    def notices(self) -> tuple[str, ...]:
        """What the user has to know whatever the model wrote."""
        return tuple(dict.fromkeys(_fact(item) for item in self.outcomes if item.state in {
            MailState.PARTIAL, MailState.UNCHANGED, MailState.UNKNOWN}))

    def verdict(self, statement: str) -> bool | None:
        """True if the outcomes show what a statement says, False if they do not, None if it is not about them."""
        statement = re.sub(r'[*_]{2,}', '', statement)
        states = {item.state for item in self.tried}
        if (_BARE_DONE.fullmatch(statement) and not self.something_done
                and any(item.refused for item in self.tried)):
            return False
        unknown = MailState.UNKNOWN in states
        if _NO_CHANGE.fullmatch(statement) and states - {MailState.UNCHANGED, MailState.WAITING}:
            return False
        if unknown and _REPEAT.search(statement) and not _CAUTION.search(statement):
            return False
        # "It was not delivered" is as wrong as "delivered" when nobody knows.
        if not _ADVICE.match(statement) and any(
                (_NOT_SENT if item.operation == 'send' else _NOT_MOVED).search(statement)
                for item in self.tried if item.state is MailState.UNKNOWN):
            return False
        if self.changed_elsewhere and _OTHER_RECORD.search(statement) and not _MAIL_WORD.search(statement):
            return None
        place = _NOW_IN.search(statement)
        if place and not _HEDGED.search(statement[:place.start()]) and not _DENIED.search(statement[:place.start()]):
            name = {'spam': 'junk'}.get(place[1].lower(), place[1].lower())
            moved = [item for item in self.tried if item.operation == name]
            if any(item.state is MailState.UNKNOWN for item in moved) or (
                    moved and re.search(r'\bnow\b', place[0], re.I) and all(item.refused for item in moved)) or (
                    moved and _COUNT.search(statement) and not self._shown(moved, statement)):
                return False
        arrived = _ARRIVED.search(statement)
        if (arrived and _MAIL_WORD.search(statement) and not _HEDGED.search(statement[:arrived.start()])
                and not _DENIED.search(statement[:arrived.start()])
                and any(item.operation == 'draft' or (item.operation == 'send' and item.state is not MailState.CHANGED)
                        for item in self.tried)):
            return False
        supported = None
        for verb in _VERB.finditer(statement):
            before = statement[:verb.start()]
            if _HEDGED.search(before):
                continue
            matching = self._named(verb)
            if matching is None or self._described(statement, verb):
                continue
            if _DENIED.search(before):
                if (matching and all(item.state is MailState.CHANGED for item in matching)
                        and (matching[0].operation == 'send' or _NO_SUBJECT.search(before))):
                    return False
                continue
            if not _reports(before, verb):
                continue
            if not matching or not self._shown(matching, statement):
                return False
            supported = True
        return supported

    def _described(self, statement: str, verb: re.Match[str]) -> bool:
        return self.mail_was_read and not _TO_SOMEONE.search(statement) and any(
            sent.end() == verb.end() and _RECEIVED.match(statement, sent.end())
            and not _ACTIVE.search(statement[:sent.start()]) for sent in _DESCRIBED_SENT.finditer(statement))

    def describes_received(self, statement: str) -> bool:
        """Whether a sentence only tells when or by whom an email was sent that the model read."""
        statement = re.sub(r'[*_]{2,}', '', statement)
        described = [self._described(statement, verb) for verb in _VERB.finditer(statement)]
        return bool(described) and all(described)

    def _named(self, verb: re.Match[str]) -> list[MailOutcome] | None:
        names = self._operations_of(verb)
        if names is None:
            drafts = [item for item in self.tried if item.operation == 'draft']
            return drafts if drafts and _DRAFT_WORD.search(verb.string) else None
        return [item for item in self.tried if item.operation in names]

    @staticmethod
    def _operations_of(verb: re.Match[str]) -> set[str] | None:
        """The mail changes that a verb can mean, or None for one that writes something."""
        permanently, deleted, other, flag = verb.groups()
        word = (deleted or other or '').lower()
        rest = verb.string[verb.end():]
        if word in {'created', 'saved', 'drafted', 'prepared', 'wrote', 'written'}:
            return None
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
        return names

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
        value = (count[1] or count[2]).lower()
        number = int(value) if value.isdigit() else _WORDS.index(value)
        return number > 0 and number in {
            sum(item.changed for item in matching), *(count for item in matching for count in (item.changed, *item.parts))}
