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
# Changes that are hard to notice or undo when they reach the wrong email.
_REVIEWED = frozenset({'delete_email', 'archive_email', 'junk', 'block_sender', 'unsubscribe_email'})
_UNCHANGED = 'so nothing changed.'
_ONE_MAILBOX = 'Do not repeat the call for every account. If it is not clear, ask the user.'

_ROW_START = re.compile(r'^\s*\d+\.\s+\*\*')
_SUBJECT = re.compile(r'^\s*\d+\.\s+\*\*(.*)\*\*')
_FIELD = re.compile(r'^\s*(UID|Folder|Account|From):\s*(.*?)\s*$')
_SCAN_ROW = re.compile(r'^\s*UID:\s*(\S+)\s{2,}Folder:\s*(.*?)\s*$')
_READ_FIELD = re.compile(r'^\*\*(UID|Folder|Account|From|Subject):\*\*\s*(.*?)\s*$')
_READER_FIELD = re.compile(r'^(Message UID|Folder|Account|From|Subject):\s*(.*?)\s*$')
_CUT = re.compile(r'characters omitted \.\.\.\]|^\[Tool result truncated')
_ACCOUNT_ROW = re.compile(r'^- \*\*(.*?)\*\*.*\n\s*email:\s*(.*?)\s*\n\s*id:\s*(\S+)', re.M)

_PERMANENT = re.compile(
    r"permanen|d[eé]finitiv|endg[uü]ltig|\bforever\b|\bfor good\b|\bexpunge\b|\bhard[- ]?delete"
    r"|\b(?:empty|clear|clean)\b[^.!?\n]*\b(?:trash|bin)\b", re.I)
_NEGATED = re.compile(r"\b(?:not|never|without|don['’]?t|do not|no)\b[^.,;!?\n]{0,24}$", re.I)

# "All unread" reaches emails that nobody listed, so the request has to name all of
# them: no count, no sender and no other limit may come before or after the target.
_MESSAGES = r"(?:e-?mails|mails?|messages)"
_ALL_UNREAD = (
    r"(?:(?:all|every|each)\s+(?:of\s+)?(?:(?:my|the)\s+)?(?:\d+\s+)?(?:new\s+)?(?:unread|unopened)(?:\s+(?:" + _MESSAGES + r"|e-?mail|message|ones?))?"
    r"|(?:(?:my|the)\s+)?(?:unread|unopened)\s+" + _MESSAGES +
    r"|tou(?:s|tes)\s+(?:les|mes)\s+(?:e-?mails|mails|messages|courriels)\s+non[- ]lus"
    r"|alle\s+(?:meine\s+)?ungelesenen\s+(?:e-?mails|mails|nachrichten)"
    r"|todos\s+(?:los|mis)\s+(?:correos|mensajes)\s+no\s+le[ií]dos)")
_IN_MAILBOX = r"(?:\s+(?:in|from)\s+(?:(?:my|the|both|all|this|that)\s+)*(?:[\w.@&'-]+\s+){0,3}?(?:inbox(?:es)?|mailbox(?:es)?|accounts?))"
_WHOLE_MAILBOX = (
    r"(?:everything|all\s+(?:my\s+)?" + _MESSAGES + r"|all\s+(?:of\s+)?the\s+" + _MESSAGES + r"(?=" + _IN_MAILBOX + r")"
    r"|(?:my|the)\s+(?:(?:whole|entire)\s+)?(?:[\w.@&'-]+\s+){0,2}?(?:inbox|mailbox))")
_TARGET_END = (
    _IN_MAILBOX + r"?(?:\s+(?:as\s+(?:read|unread|seen)|comme\s+lus|als\s+gelesen|como\s+le[ií]dos"
    r"|(?:to|in|into)\s+(?:(?:the|my)\s+)?(?:trash|bin|archive|junk|spam)|permanently|please|now))*"
    r"\s*(?:$|[.,;!?\n]|(?:and|then)\b)")
_EVERY_UNREAD = re.compile(r"\b" + _ALL_UNREAD + _TARGET_END, re.I)
_EVERYTHING = re.compile(r"\b" + _WHOLE_MAILBOX + _TARGET_END, re.I)
_LIMITED = re.compile(r"(?:\b(?:first|last|latest|newest|oldest|next|other|some|few|of|from|except|but|one|two|three|four|five"
                      r"|six|seven|eight|nine|ten)|\d)\s+$", re.I)

# The verb right before the target: "list my unread emails and delete the first" changes one email.
_VERBS = {
    'delete': r"delet\w*|remov\w*|trash|bin|move|clear|clean|supprim\w*|l[oö]sch\w*|elimin\w*|borr\w*",
    'archive': r"archiv\w*|move",
    'junk': r"junk|move|put|send|mark|report|flag",
    'mark_read': r"mark\w*|marqu\w*|set|flag",
    'mark_unread': r"mark\w*|marqu\w*|set|flag",
}
_ORDERS = {action: re.compile(r"\b(?:" + verbs + r")\s+(?:(?!(?:and|then|et|und|y)\b)[\w'’]+\s+){0,3}$", re.I)
           for action, verbs in _VERBS.items()}

_JUNK_ORDER = re.compile(r"\b(?:move|put|send|mark|report|flag)\b[^.;!?\n]*\b(?:junk|spam)\b|^\s*(?:please\s+)?junk\b", re.I)
_READ_ORDER = re.compile(r"\bmark\b[^.;!?\n]*\bread\b", re.I)
_UNREAD_ORDER = re.compile(r"\bmark\b[^.;!?\n]*\bunread\b", re.I)

# An answer that accepts the question as it was asked and adds nothing to it.
_YES = re.compile(r"(?:yes|yeah|yep|yup|sure|ok|okay|go\s+ahead|do\s+it|please\s+do|confirmed|oui|ja|s[ií])\b", re.I)
_YES_WORDS = frozenset(
    "yes yeah yep yup sure ok okay go ahead do it them that those all please thanks thank you confirmed delete remove "
    "permanently forever oui ja si sí merci danke gracias".split())
# The app adds these lines below an answer.
_OUTCOME_NOTE = re.compile(r"External operation\b.*")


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


class SelectionReview(str):
    """A refusal that asks the model to look at its selection once more.

    ``selection`` is what the engine passes back as ``reviewed`` after the model
    has received this text.
    """
    selection: tuple = ()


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
    """Yield (uid, Place, "subject" from sender) from the lines the email server writes, never from mail text."""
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
            subject = _SUBJECT.match(line)
            row = {'Subject': subject[1]} if subject else {}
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
            yield row['UID'], Place(_label(account), row.get('Folder') or folder), _describe(row)


def _describe(row):
    subject, sender = (re.sub(r'\s+', ' ', str(row.get(key) or '')).strip()[:80] for key in ('Subject', 'From'))
    return (json.dumps(subject, ensure_ascii=False) if subject else 'subject not shown') + (
        f' from {json.dumps(sender, ensure_ascii=False)}' if sender else '')


class EmailTargets:
    """Where this conversation has shown each email UID."""

    def __init__(self, observations=(), reader=None):
        self.places = {}
        self.emails = {}
        self.account_ids = {}
        self.observations = list(observations)
        for seen in self.observations:
            if not seen.ok:
                continue
            if seen.tool == 'list_email_accounts':
                for name, address, account_id in _ACCOUNT_ROW.findall(seen.text):
                    self.account_ids[account_id.casefold()] = _label(f'{name} <{address}>')
            elif seen.tool in _READ_TOOLS:
                for uid, place, email in _rows(seen):
                    self.places.setdefault(uid, set()).add(place)
                    self.emails[uid, place] = email
        if reader:
            fields = {}
            for line in str(reader).split('Message body preview:', 1)[0].splitlines():
                match = _READER_FIELD.match(line)
                if match:
                    fields.setdefault(match[1], match[2])
            if fields.get('Message UID'):
                place = Place(_label(fields.get('Account')), fields.get('Folder') or 'INBOX')
                self.places.setdefault(fields['Message UID'], set()).add(place)
                self.emails[fields['Message UID'], place] = _describe(fields)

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
                          f'folder, each with only the UIDs the user means there. {shown}')
        if not matches:
            return args, (f'The account or folder does not match the email that was found, {_UNCHANGED} '
                          f'Use the exact account and folder. {shown}')
        return args, (f'The same UID belongs to different emails, {_UNCHANGED} Pass the account and folder of '
                      f'the emails the user means, and only their UIDs. {_ONE_MAILBOX} {shown}')


    def review(self, args, uids, user_text, reviewed):
        """Ask once to compare the selected emails with the request.

        A model that listed two accounts can take a number from the wrong list.
        The number, account and folder then belong together, but to another email.
        """
        place = Place(str(args.get('account') or ''), str(args.get('folder') or ''))
        selection = (place.account.casefold(), place.folder.casefold(), frozenset(uids))
        if any(selection[:2] == seen[:2] and selection[2] <= seen[2] for seen in reviewed):
            return None
        elsewhere = [uid for uid in uids if not _named_by_user(uid, user_text) and any(
            other.account and self._named_account(other.account).casefold() != selection[0]
            for other in self.places.get(uid, ()))]
        if not elsewhere or not place.account:
            return None
        emails = '; '.join(f'UID {uid}: {self.emails.get((uid, place), "subject not shown")}' for uid in uids)
        notice = SelectionReview(
            f'Check the selection first, {_UNCHANGED} Another account has emails with the same UIDs. '
            f'This call selects, in {place}: {emails}. Compare each one with what the user asked for. '
            'If all of them are right, send the same call again. If not, send it with only the right uids.')
        notice.selection = selection
        return notice


def _named_by_user(uid, text):
    text = str(text or '')
    return bool(re.search(r'\buids?\b|\bids?\b|#', text, re.I)
                and re.search(rf'(?<![\w.]){re.escape(uid)}(?!\w)', text))


def _asks(pattern, text):
    return any(not _NEGATED.search(text[:match.start()]) for match in pattern.finditer(text))


def _asks_for_all(pattern, action, text):
    order = _ORDERS.get(action)
    for match in pattern.finditer(text):
        before = text[:match.start()]
        if order and order.search(before) and not _NEGATED.search(before) and not _LIMITED.search(before):
            return True
    return False


def _request(user_text, previous_answer):
    """The user's words, plus the question they answer when they only say yes."""
    user_text = str(user_text or '')
    words = re.findall(r"[^\W\d_]+", user_text.casefold())
    if not _YES.match(user_text.strip()) or not _YES_WORDS.issuperset(words):
        return user_text
    lines = str(previous_answer or '').strip().splitlines()
    while lines and (not lines[-1].strip() or _OUTCOME_NOTE.match(lines[-1].strip())):
        lines.pop()
    # Only the question itself; the text before it may quote an email.
    question = re.split(r'(?<=[.!?])\s+', lines[-1].strip())[-1] if lines else ''
    return f'{user_text}\n{question}' if question.endswith('?') else user_text


def _operation(tool, args):
    """What a call does to an email, whichever tool carries it."""
    if tool in {'bulk_email', 'manage_email_state'}:
        action = str(args.get('action') or '')
        return {'delete': 'delete_email', 'archive': 'archive_email'}.get(action, action)
    if tool == 'mark_email_read':
        return 'mark_unread' if args.get('read') is False else 'mark_read'
    return tool


def _requested_operations(user_text):
    from backend.agent.capabilities import email_mutation_scope

    asked = {tool for tool in email_mutation_scope(user_text) if tool != 'bulk_email'}
    for pattern, operation in ((_JUNK_ORDER, 'junk'), (_READ_ORDER, 'mark_read'), (_UNREAD_ORDER, 'mark_unread')):
        if _asks(pattern, str(user_text or '')):
            asked.add(operation)
    return asked


def _uids(args):
    many = args.get('uids')
    uids = [args.get('uid'), *(many if isinstance(many, list) else [many])]
    return list(dict.fromkeys(str(uid).strip() for uid in uids if str(uid or '').strip()))


def _failed_moves(observations):
    return [seen for seen in observations
            if seen.earlier and seen.ran and not seen.ok and seen.tool in MOVE_TOOLS
            and seen.args.get('action') != 'unarchive'
            and _UNCHANGED not in seen.text and 'is required' not in seen.text]


def _after_failure(tool, args, failures, targets, user_text):
    """Whether a change must wait for the user because a delete or archive failed in this turn."""
    operation = _operation(tool, args)
    if operation in {_operation(seen.tool, seen.args) for seen in failures}:
        return True
    if operation not in _requested_operations(user_text) or args.get('all_unread'):
        return True
    # "Archive the first and delete the second": the second order is not about the first email.
    uids = _uids(args)
    place = targets.bind(args, uids, user_text)[0]
    for seen in failures:
        if seen.args.get('all_unread') or not uids:
            return True
        if not set(uids) & set(_uids(seen.args)):
            continue
        failed_place = targets.bind(seen.args, _uids(seen.args), user_text)[0]
        if not all(where.get('account') for where in (place, failed_place)) or all(
                str(place.get(key) or '').casefold() == str(failed_place.get(key) or '').casefold()
                for key in ('account', 'folder')):
            return True
    return False


# How the email server's result starts when "confirm before sending" held an email back.
STAGED_EMAIL = 'Draft staged for approval'
_EMAIL_RESULTS = (
    (STAGED_EMAIL, 'staged'),
    ('Created Odysseus email draft', 'draft'), ('Created Odysseus reply draft', 'draft'),
    ('Generated AI reply and created Odysseus compose draft', 'draft'),
    ('Sent email to', 'sent'), ('Replied to UID', 'sent'),
)


def written_email(result):
    """What a tool result says about an email: ``staged`` for approval, an open ``draft``, ``sent``, or nothing."""
    text = next((str(result[key]).lstrip() for key in ('stdout', 'output') if result.get(key)), '') if isinstance(
        result, dict) else ''
    return next((state for start, state in _EMAIL_RESULTS if text.startswith(start)), '')


def _stored_result(content):
    try:
        return json.loads(content)
    except (TypeError, ValueError):
        return {'stdout': content}


@dataclass(frozen=True)
class WaitingEmail:
    """The email the chat wrote last, while it is still the user's to send."""
    state: str = ''  # "staged" for approval, or an open "draft"
    drafts: tuple = ()  # document IDs
    words: frozenset = frozenset()  # of its recipient and subject

    def __bool__(self):
        return bool(self.state)


def _words(text):
    return set(re.findall(r"[^\W_]+", str(text or '').casefold().replace('’', "'").replace("'", '')))


def waiting_email(session):
    """What the last turn that wrote an email left for the user to send, if anything."""
    waiting = WaitingEmail()
    for item in getattr(session, 'history', None) or ():
        metadata = item.get('metadata') if isinstance(item, dict) else getattr(item, 'metadata', None)
        turn = metadata.get('clean_v3_turn') if isinstance(metadata, dict) else None
        state, drafts, words = '', [], set()
        for message in turn if isinstance(turn, list) else ():
            if not isinstance(message, dict):
                continue
            for call in message.get('tool_calls') or ():
                function = call.get('function') or {}
                if canonical_tool(function.get('name') or '') in {'send_email', 'draft_email'}:
                    args = _stored_result(function.get('arguments'))
                    if isinstance(args, dict):
                        words |= _words(str(args.get('to') or '').split('@')[0]) | _words(args.get('subject'))
            result = _stored_result(message.get('content')) if message.get('role') == 'tool' else None
            if written := written_email(result):
                state = 'staged' if (state, written) == ('staged', 'draft') else written
                drafts += re.findall(r'\(#document-([\w-]+)\)', str(result.get('stdout') or result.get('output')))
        if state:
            waiting = WaitingEmail('' if state == 'sent' else state, tuple(dict.fromkeys(drafts)), frozenset(words))
    return waiting


_SEND_WORDS = frozenset(
    'send sent sending ship deliver delivered approve approved resend envoie envoyer envoyez schick sende senden '
    'envía envia enviar manda'.split())
_ARRIVED_WORDS = frozenset('arrive arrived get got gotten receive received'.split())
_NOT_WORDS = frozenset('not never no hasnt havent didnt isnt wasnt'.split())
_AGREE_WORDS = frozenset('yes yeah yep yup sure ok okay oui ja si sí'.split())
_SEND_FILLERS = _NOT_WORDS | frozenset(
    'it its them both all that thats this those these the email emails mail mails message messages draft drafts reply replies '
    'to for him her i im you we they he she my your is was has have had did does do dont doesnt go ahead try retry again '
    'proceed continue confirm confirmed please yet still why then just really already can could would will should '
    'want need needs be been urgent important asap now immediately right away straight anyway so and but with by thanks thank '
    'use using out off looks look sounds reads seems good great perfect fine nice excellent awesome lovely cool correct ready '
    'happy lgtm well very absolutely definitely of course le la les lo moi maintenant jetzt ahora es sie bitte'.split())
_AGREED = re.compile(
    r"(?:(?:yes|yeah|yep|yup|sure|ok|okay|please|just|now|then|so|go\s+ahead|do\s+(?:it|that|so)|try(?:\s+(?:it|that))?|retry|again|"
    r"proceed|continue|confirm(?:ed)?|use|with|and|oui|ja|s[ií])\b[\s,.!]*)+", re.I)
_ANOTHER_WAY = re.compile(
    r'\b(?:(?:some|an)\s*other\s+way|differently|(?:an?|the|your)?\s*(?:python\s+)?script|python|bash|(?:the\s+)?api|tools?)\b', re.I)
# "Did Anna send it?" and "send me ..." are about somebody else's email.
_OTHER_SENDER = re.compile(
    r"\b(?:did|does|has|have|had)(?:n['’]?t)?\s+(?!(?:you|i|we|it|they|the|that|this|these|those|my|your)\b)\w+\s+(?:\w+\s+)?(?:send|sent|approve|approved)\b", re.I)


def says_send(text):
    return bool(_words(text) & _SEND_WORDS)


def _last_answer(session):
    """The last answer's text, and whether it was also about other work, such as a script."""
    for item in reversed(getattr(session, 'history', None) or ()):
        role, content, metadata = (item.get(key) if isinstance(item, dict) else getattr(item, key, None)
                                   for key in ('role', 'content', 'metadata'))
        if role != 'assistant':
            continue
        turn = metadata.get('clean_v3_turn') if isinstance(metadata, dict) else None
        used = {canonical_tool((call.get('function') or {}).get('name') or '')
                for message in (turn if isinstance(turn, list) else ()) if isinstance(message, dict)
                for call in message.get('tool_calls') or ()}
        text = str(content or '').strip()
        return text, any('email' not in tool for tool in used) or bool(re.search(r'\b(?:scripts?|failed|errors?)\b', text, re.I))
    return '', False


def only_asks_to_send(user_text, session, waiting):
    """Whether this message is about nothing but sending the waiting email, such as "it hasn't arrived, send it now".

    Every word has to fit, so a new recipient, a change or another task never counts.
    """
    text = str(user_text or '')
    plain = _ANOTHER_WAY.sub(' ', text)
    words = _words(plain)
    if not waiting or _OTHER_SENDER.search(text) or words - _SEND_WORDS - _ARRIVED_WORDS - _AGREE_WORDS - _SEND_FILLERS - waiting.words:
        return False
    if words & _SEND_WORDS:
        return True
    if words & _ARRIVED_WORDS:
        # "It hasn't arrived", "Anna didn't get it", but not "did I get mail?".
        return bool(words & _NOT_WORDS and words & {'it', 'them', 'the', 'this', 'that'} and not words & {'i', 'my', 'we'})
    # "Yes" and "try again" mean what the last answer was about, or the question it ended with.
    if not _AGREED.fullmatch(plain.strip()) and not (plain != text and not plain.strip()):
        return False
    answer, other_work = _last_answer(session)
    asked = answer.endswith('?')
    about = re.split(r'(?<=[.!?])\s+', answer)[-1] if asked else answer
    return bool((asked and words & _AGREE_WORDS or not other_work)
                and re.search(r'\b(?:send|sent|approv\w*|waiting)\b', about, re.I))


def waiting_email_answer(waiting):
    """The app's own answer to a request to send an email that only the user can send."""
    links = ' and '.join(
        f'[{"the draft" if len(waiting.drafts) == 1 else f"draft {number}"}](#document-{document})'
        for number, document in enumerate(waiting.drafts, 1)) or 'the draft'
    if waiting.state == 'draft':
        return ('I have not sent it, because "confirm before sending" is on. '
                f'To send it yourself, open {links} in Odysseus and press Send.')
    return ('I have not sent it. The email is waiting for your approval, because "confirm before sending" is on. '
            'It goes out once you approve it.'
            + (f' There is also an open draft: to send that yourself, open {links} in Odysseus and press Send.'
               if waiting.drafts else ''))


def bind_email_change(name, args, *, user_text='', previous_answer='', observations=(), reader=None,
                      reviewed=()):
    """Check one proposed email change. Returns ``(args, error)``.

    ``reviewed`` holds the selections the model was asked to check earlier in
    this turn. ``None`` skips that question.

    The returned arguments name the account and folder explicitly, so the mail
    server cannot fall back to its default account.
    """
    tool = canonical_tool(name)
    if tool not in CHANGE_TOOLS or not isinstance(args, dict):
        return args, None
    targets = EmailTargets(observations, reader)
    failures = _failed_moves(observations) if tool != 'reply_to_email' else []
    if failures and _after_failure(tool, args, failures, targets, user_text):
        return args, ('An email could not be deleted or archived in this turn, so this change was not made. '
                      'Stop and tell the user what failed. Do not try another action or other emails.')
    request = _request(user_text, previous_answer)
    if tool in {'delete_email', 'bulk_email'} and args.get('permanent') and not _asks(_PERMANENT, request):
        return args, (f'The user did not ask to delete permanently, {_UNCHANGED} '
                      'Move the email to Trash instead, or ask the user.')
    if tool == 'bulk_email' and args.get('all_unread'):
        action = str(args.get('action') or '')
        wanted = _asks_for_all(_EVERY_UNREAD, action, request) or (
            action == 'mark_read' and _asks_for_all(_EVERYTHING, action, request))
        if not wanted:
            return args, (f'The user did not ask to change all unread emails, {_UNCHANGED} '
                          'Pass the uids of the emails the user means, or ask the user.')
        return args, None
    uids = _uids(args)
    if not uids:
        return args, None
    bound, error = targets.bind(args, uids, user_text)
    if not error and reviewed is not None and _operation(tool, args) in _REVIEWED:
        error = targets.review(bound, uids, user_text, reviewed)
    return bound, error
