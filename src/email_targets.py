"""Which email a proposed change applies to, for every agent engine.

A mail server numbers messages per folder, so the same UID names different
emails in two accounts, and in two folders of one account. A change is bound to
the account and folder in which the conversation actually showed that UID.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

from src.turn_contract import canonical_tool

MOVE_TOOLS = frozenset({'delete_email', 'archive_email', 'bulk_email'})
CHANGE_TOOLS = MOVE_TOOLS | {
    'mark_email_read', 'manage_email_state', 'block_sender', 'unsubscribe_email', 'reply_to_email',
}
_READ_TOOLS = frozenset({
    'list_emails', 'search_emails', 'read_email', 'scan_spam', 'scan_email_unsubscribes',
})
_UNCHANGED = 'so nothing changed.'

_ROW_START = re.compile(r'^\s*\d+\.\s+\*\*')
_FIELD = re.compile(r'^\s*(UID|Folder|Account):\s*(.*?)\s*$')
_SCAN_ROW = re.compile(r'^\s*UID:\s*(\S+)\s{2,}Folder:\s*(.*?)\s*$')
_READ_FIELD = re.compile(r'^\*\*(UID|Folder|Account):\*\*\s*(.*?)\s*$')
_READER_FIELD = re.compile(r'^(Message UID|Folder|Account):\s*(.*?)\s*$')
_CUT = re.compile(r'characters omitted \.\.\.\]|^\[Tool result truncated')
_ACCOUNT_ROW = re.compile(r'^- \*\*(.*?)\*\*.*\n\s*email:\s*(.*?)\s*\n\s*id:\s*(\S+)', re.M)

_PERMANENT = re.compile(
    r"permanen|d[eé]finitiv|endg[uü]ltig|\bforever\b|\bfor good\b|\bexpunge\b|\bhard[- ]?delete"
    r"|\b(?:empty|clear|clean)\b[^.!?\n]*\b(?:trash|bin)\b", re.I)
_EVERY_UNREAD = re.compile(r"\bunread\b|\bun-?opened\b|\bnon[- ]lus?\b|\bungelesen|\bno le[ií]d", re.I)
_EVERYTHING = re.compile(r"\b(?:all|every\w*|inbox|mailbox|tou[st]\w*|alle\w*|tod[oa]s?)\b", re.I)
_NEGATED = re.compile(r"\b(?:not|never|without|don['’]?t|do not|no)\b[^.,;!?\n]{0,24}$", re.I)
_CONTINUES = 8  # words; a longer message states its own request


@dataclass(frozen=True)
class Observation:
    """One finished tool call. ``earlier`` marks an earlier round of the current turn."""
    tool: str
    args: dict
    text: str
    ok: bool
    ran: bool = True
    earlier: bool = False


@dataclass(frozen=True)
class Place:
    account: str
    folder: str

    def __str__(self):
        return f'account "{self.account}", folder "{self.folder}"' if self.account else f'folder "{self.folder}"'


def _args(value):
    try:
        decoded = json.loads(value) if isinstance(value, str) else value
    except ValueError:
        return {}
    return decoded if isinstance(decoded, dict) else {}


def _plain_text(content):
    """The tool's own text, out of the JSON envelope the engines may save it in."""
    text = str(content or '')
    try:
        decoded = json.loads(text)
    except ValueError:
        if text.lstrip().startswith('{'):
            # A length limit cut the envelope before its closing quote.
            text = text.replace('\\n', '\n').replace('\\"', '"')
        return text, {}
    if not isinstance(decoded, dict):
        return text, {}
    for key in ('stdout', 'output', 'response', 'results'):
        if isinstance(decoded.get(key), str) and decoded[key]:
            return decoded[key], decoded
    return str(decoded.get('error') or text), decoded


def observations_from_messages(messages, turn_start=None):
    """Read finished calls from native assistant/tool messages.

    Messages from ``turn_start`` on belong to the current turn. The last group
    of calls there may still be running, so its failures are not earlier ones.
    """
    messages = [m for m in messages or () if isinstance(m, dict)]
    last_call = max((i for i, m in enumerate(messages) if m.get('tool_calls')), default=-1)
    calls, found = {}, []
    group = -1
    for index, message in enumerate(messages):
        if message.get('tool_calls'):
            group = index
            for call in message['tool_calls']:
                function = call.get('function') or {}
                calls[call.get('id')] = canonical_tool(function.get('name') or ''), _args(function.get('arguments'))
        if message.get('role') != 'tool' or message.get('tool_call_id') not in calls:
            continue
        tool, args = calls[message['tool_call_id']]
        if tool not in _READ_TOOLS | CHANGE_TOOLS | {'list_email_accounts'}:
            continue
        text, envelope = _plain_text(message.get('content'))
        failed = bool(envelope.get('error')) or envelope.get('exit_code') not in (None, 0)
        found.append(Observation(
            tool, args, text, not failed,
            ran=not envelope.get('blocked') and envelope.get('error_category') != 'invalid_tool_arguments',
            earlier=turn_start is not None and index >= turn_start and group < last_call))
    return found


def observations_from_events(events, current_round=None):
    """Read finished calls from the tool events the server records per turn."""
    found = []
    for event in events or ():
        if not isinstance(event, dict):
            continue
        tool = canonical_tool(str(event.get('tool') or ''))
        if tool not in _READ_TOOLS | CHANGE_TOOLS | {'list_email_accounts'}:
            continue
        text, envelope = _plain_text(event.get('output'))
        failed = (bool(event.get('error')) or event.get('exit_code') not in (None, 0)
                  or bool(envelope.get('error')))
        found.append(Observation(
            tool, _args(event.get('command')), text, not failed,
            ran=not event.get('blocked') and event.get('execution_attempted') is not False,
            earlier=current_round is not None and event.get('round', 0) < current_round))
    return found


def observations_from_session(session):
    """Tool events stored on the earlier answers of a chat."""
    found = []
    for item in getattr(session, 'history', None) or ():
        metadata = item.get('metadata') if isinstance(item, dict) else getattr(item, 'metadata', None)
        if isinstance(metadata, dict) and isinstance(metadata.get('tool_events'), list):
            found.extend(observations_from_events(metadata['tool_events']))
    return found


def _label(value):
    """Reading prints ``Name (address)``; listing prints ``Name <address>``."""
    value = re.sub(r'\s+', ' ', str(value or '')).strip()
    value = re.sub(r'\s*\(\)$', '', value)
    return re.sub(r'\s*\(([^()\s]+@[^()\s]+)\)$', r' <\1>', value)


def _rows(observation):
    """Yield (uid, Place) from the lines the email server writes, never from mail text."""
    folder = str(observation.args.get('folder') or 'INBOX')
    text = observation.text
    if observation.tool == 'read_email':
        text, field = text.split('\n---\n', 1)[0], _READ_FIELD
    else:
        field = _FIELD
    rows, row = [], None
    for line in text.splitlines():
        if _CUT.search(line):
            # The lines on both sides of a cut belong to different emails.
            row = None
            continue
        if _ROW_START.match(line):
            row = {}
            rows.append(row)
            continue
        scan = _SCAN_ROW.match(line) if observation.tool == 'scan_email_unsubscribes' else None
        match = scan or field.match(line)
        if not match:
            continue
        if scan:
            entries = (('UID', scan[1]), ('Folder', scan[2]))
        else:
            entries = ((match[1], match[2]),)
        for key, value in entries:
            if row is None or (key == 'UID' and 'UID' in row):
                row = {}
                rows.append(row)
            row.setdefault(key, value)
    named = any('Account' in row for row in rows)
    for row in rows:
        if row.get('UID') and (not named or row.get('Account')):
            account = row.get('Account') or observation.args.get('account')
            yield row['UID'], Place(_label(account), row.get('Folder') or folder)


class EmailTargets:
    """Where this conversation has shown each email UID."""

    def __init__(self, observations=(), reader=None):
        self.places = {}
        self.account_ids = {}
        self.observations = list(observations)
        for seen in self.observations:
            if not seen.ok:
                continue
            if seen.tool == 'list_email_accounts':
                for name, address, account_id in _ACCOUNT_ROW.findall(seen.text):
                    self.account_ids[account_id.casefold()] = _label(f'{name} <{address}>')
            elif seen.tool in _READ_TOOLS:
                for uid, place in _rows(seen):
                    self.places.setdefault(uid, set()).add(place)
        if reader:
            fields = {}
            for line in str(reader).split('Message body preview:', 1)[0].splitlines():
                match = _READER_FIELD.match(line)
                if match:
                    fields.setdefault(match[1], match[2])
            if fields.get('Message UID'):
                self.places.setdefault(fields['Message UID'], set()).add(
                    Place(_label(fields.get('Account')), fields.get('Folder') or 'INBOX'))

    def _named_account(self, selector):
        """The one shown account a selector means, or the selector itself."""
        wanted = _label(selector).casefold()
        known = {place.account for places in self.places.values() for place in places if place.account}
        listed = self.account_ids.get(wanted)
        if listed:
            return listed
        exact = [label for label in known if wanted == label.casefold()
                 or wanted in {part.strip().casefold() for part in re.split(r'[<>]', label) if part.strip()}]
        partial = exact or [label for label in known if wanted in label.casefold()]
        return partial[0] if len(partial) == 1 else _label(selector)

    def bind(self, args, uids, user_text):
        """Return ``(args, error)`` with the account and folder these UIDs were shown in."""
        common, known = None, False
        for uid in uids:
            places = self.places.get(uid)
            if not places:
                if _named_by_user(uid, user_text):
                    continue
                return args, (f'UID {uid} was not in a successful email result and the user did not give it, '
                              f'{_UNCHANGED} Find the email with search_emails or list_emails first.')
            known = True
            common = set(places) if common is None else common & places
        if not known:
            return args, None
        account = str(args.get('account') or '').strip()
        folder = str(args.get('folder') or '').strip()
        matches = common
        if account:
            wanted = self._named_account(account).casefold()
            matches = {p for p in matches if not p.account or p.account.casefold() == wanted}
        if folder:
            matches = {p for p in matches if p.folder.casefold() == folder.casefold()}
        if len(matches) == 1:
            place = next(iter(matches))
            bound = {**args, 'folder': place.folder}
            if place.account:
                bound['account'] = place.account
            return bound, None
        shown = '; '.join(
            f'UID {uid}: ' + ' or '.join(sorted(map(str, self.places[uid])))
            for uid in uids if uid in self.places)
        if not common:
            return args, (f'These emails are not in one mailbox, {_UNCHANGED} Make one call per account and '
                          f'folder. {shown}')
        if not matches:
            return args, (f'The account or folder does not match the email that was found, {_UNCHANGED} '
                          f'Use the exact account and folder. {shown}')
        return args, (f'The same UID belongs to different emails, {_UNCHANGED} Pass the account and folder of '
                      f'the email the user means. If that is not clear, ask the user. {shown}')


def _named_by_user(uid, text):
    text = str(text or '')
    return bool(re.search(r'\buids?\b|\bids?\b|#', text, re.I)
                and re.search(rf'(?<![\w.]){re.escape(uid)}(?!\w)', text))


def _asks(pattern, text):
    return any(not _NEGATED.search(text[:match.start()]) for match in pattern.finditer(text))


def _request(user_text, previous_answer):
    """The user's words, plus the question they answer when they only say yes."""
    user_text = str(user_text or '')
    if len(user_text.split()) <= _CONTINUES and str(previous_answer or '').rstrip().endswith('?'):
        # Only the question itself; the text before it may quote an email.
        question = re.split(r'(?<=[.!?])\s+|\n', str(previous_answer).strip())[-1]
        return f'{user_text}\n{question}'
    return user_text


def _operation(tool, args):
    if tool != 'bulk_email':
        return tool
    return {'delete': 'delete_email', 'archive': 'archive_email'}.get(str(args.get('action') or ''), tool)


def _failed_move(observations):
    for seen in observations:
        if (seen.earlier and seen.ran and not seen.ok and seen.tool in MOVE_TOOLS
                and _UNCHANGED not in seen.text and 'is required' not in seen.text):
            return seen
    return None


def bind_email_change(name, args, *, user_text='', previous_answer='', observations=(), reader=None):
    """Check one proposed email change. Returns ``(args, error)``.

    The returned arguments name the account and folder explicitly, so the mail
    server cannot fall back to its default account.
    """
    tool = canonical_tool(name)
    if tool not in CHANGE_TOOLS or not isinstance(args, dict):
        return args, None
    failure = _failed_move(observations) if tool != 'reply_to_email' else None
    if failure is not None:
        from backend.agent.capabilities import email_mutation_scope

        operation = _operation(tool, args)
        if (operation == _operation(failure.tool, failure.args)
                or operation not in email_mutation_scope(user_text)):
            return args, ('An email could not be deleted or archived in this turn, so this change was not made. '
                          'Stop and tell the user what failed. Do not try another action or other emails.')
    request = _request(user_text, previous_answer)
    if tool in {'delete_email', 'bulk_email'} and args.get('permanent') and not _asks(_PERMANENT, request):
        return args, (f'The user did not ask to delete permanently, {_UNCHANGED} '
                      'Move the email to Trash instead, or ask the user.')
    if tool == 'bulk_email' and args.get('all_unread'):
        wanted = _asks(_EVERY_UNREAD, request) or (
            args.get('action') == 'mark_read' and _asks(_EVERYTHING, request))
        if not wanted:
            return args, (f'The user did not ask to change all unread emails, {_UNCHANGED} '
                          'Pass the uids of the emails the user means, or ask the user.')
        return args, None
    many = args.get('uids')
    uids = [args.get('uid'), *(many if isinstance(many, list) else [many])]
    uids = list(dict.fromkeys(str(uid).strip() for uid in uids if str(uid or '').strip()))
    if not uids:
        return args, None
    return EmailTargets(observations, reader).bind(args, uids, user_text)
