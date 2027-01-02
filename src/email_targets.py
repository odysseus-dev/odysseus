"""Which email a proposed change applies to, for every agent engine.

A mail server numbers messages per folder, so the same UID names different
emails in two accounts, and in two folders of one account. A change is bound to
the account and folder in which the conversation actually showed that UID.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass

from src.turn_contract import canonical_tool

logger = logging.getLogger(__name__)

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

# "Delete the emails from Bob in my Work account" names where the emails are.
_ACCOUNT_IN_REQUEST = re.compile(r"\bin\s+(?:my|the)\s+((?:[\w&.@'-]+\s+){0,3}?)account\b", re.I)
# "My old Work account" is still Work. "My work GitHub account" is an account at GitHub.
_DESCRIBED_ACCOUNT = re.compile(r"(?:(?:old|new|main|own)\s+)+", re.I)
# "But not in my Work account" and "except the ones in my Work account" keep that account out.
_KEPT_OUT = re.compile(
    r"(?:\b(?:not|nor|never|except(?:\s+for)?|excluding|outside(?:\s+of)?|without|besides|(?:other|rather)\s+than|apart\s+from"
    r"|aside\s+from|instead\s+of|unless\s+(?:it\s+is|they\s+are|it['’]s|they['’]re))"
    r"|\b(?:do\s+not|don['’]?t|never)\s+(?:delete|remove|trash|archive|move|touch|change|mark|junk))"
    r"\s+(?:(?:any\s+of\s+|all\s+of\s+)?(?:the\s+|any\s+|my\s+)?(?:ones?|those|them|e-?mails?|mails?|messages|any|anything|everything)\s+)?$",
    re.I)
# "Don't delete the emails in my Work account, archive them" keeps nothing out, and "leave the ones in my
# Work account" can be said in too many ways. These ask, and no mailbox is guessed.
_KEPT_ORDER = re.compile(r"(?:do\s+not|don['’]?t|never)\s+(?:delete|remove|trash|archive|move|mark|junk)\b", re.I)
_UNCLEAR_ACCOUNT = re.compile(
    r"(?:\b(?:leave|keep|skip|ignore|avoid|spare|nothing|(?:everywhere|everything|all)\s+but|(?:except|unless)\s+if"
    r"|(?:do\s+not|never)\s+(?:delete|remove|trash|archive|move|mark|junk))\b|n['’]t\b)[^.;!?\n,]*$", re.I)
_ANY_ACCOUNT = re.compile(r"\be-?mail\b|\bmail\b", re.I)

# An answer that accepts the question as it was asked and adds nothing to it.
_YES = re.compile(r"(?:yes|yeah|yep|yup|sure|ok|okay|go\s+ahead|do\s+it|please\s+do|confirmed|oui|ja|s[ií])\b", re.I)
_YES_WORDS = frozenset(
    "yes yeah yep yup sure ok okay go ahead do it them that those all please thanks thank you confirmed delete remove "
    "permanently forever oui ja si sí merci danke gracias bitte por favor "
    "supprime supprimer le la les löschen lösche sie es eliminar eliminarlo elimínalo borrar borrarlo bórralo".split())
_SENTENCE_END = re.compile(r'(?<=[.!?])\s+|\n+')
# "Should I proceed?" names no change, so it asks about the plan in the sentence before it.
_PERMANENT_PLAN = re.compile(
    r"I(?:['’]ll| will|['’]m going to| am going to) "
    r"(?:(?:permanently|hard)[- ]delete|delete (?:[\w'’-]+ ){1,4}permanently)\b[^?]*[.!] "
    r"(?:(?:should|shall|may|can) I|(?:do you |would you )?(?:want|like) me to|ok(?:ay)? to) "
    r"(?:proceed|go ahead|continue|do (?:it|that|this))(?: now)?\?"
    r"|Je (?:vais|veux) (?:l[ea]s? )?supprimer (?:[\w'’-]+ ){0,4}d[eé]finitiv\w*\b[^?]*[.!] "
    r"(?:(?:vous |tu )?confirme[sz](?:[- ](?:vous|tu))?|(?:dois|puis)-je continuer|je continue"
    r"|(?:voulez-vous|veux-tu|tu veux) que je continue) ?\?", re.I)
# "Reply to me in French" is about the answer in the chat.
_REPLY_ORDER = re.compile(
    r"\b(?:reply|respond|write\s+back|answer\s+(?:it|him|her|them|(?:that|this)(?:\s+(?:e-?mail|message|one))?)\b)"
    r"(?!\s+(?:to\s+)?me\b)", re.I)
_NO_REPLY = re.compile(r"\b(?:not|never|don['’]?t|without|instead\s+of)\s+(?:\w+\s+)?(?:repl(?:y|ying)|respond|answer)", re.I)
# "Reply, and also write a separate new email to her" asks for two emails.
_SEPARATE_EMAIL = re.compile(
    r"\b(?:write|send|draft|compose|create|prepare)\s+(?:(?:him|her|them|[\w.+-]+@[\w.-]+|(?-i:[A-Z])\w+)\s+)?"
    r"(?:another|an?\s+(?:\w+,?\s+){0,2}?(?:new|separate|second|different))\s+(?:\w+\s+){0,2}?(?:e-?mail|mail|message|draft|one)\b", re.I)
_DESCRIBED_SENDER = re.compile(r' from ("(?:[^"\\]|\\.)*")$')
_ADDRESS = re.compile(r'[^\s<>(),;"]+@[^\s<>(),;"]+')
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


class Mailbox(str):
    """A connected mailbox, written like the email server writes it."""
    address = ''
    id = ''
    enabled = True


def named_accounts(text, accounts):
    """The accounts a request names as "in my ... account", as two lists of ``(name, mailboxes)``.

    The second list holds the ones the user keeps out, as in "but not in my Work account".
    "In my email account" names none, unless a mailbox is called that.
    """
    text = str(text or '').replace('\u2019', "'")
    wanted, kept_out = {}, {}
    for match in _ACCOUNT_IN_REQUEST.finditer(text):
        name = ' '.join(match[1].split())
        called = accounts_called(name, accounts)
        if called or _without_mail(name):
            before = text[:match.start()]
            out, unclear = _KEPT_OUT.search(before), _UNCLEAR_ACCOUNT.search(before)
            found = kept_out if out or unclear else wanted
            if unclear and (not out or _KEPT_ORDER.match(out[0])):
                called = []
            found.setdefault(frozenset(called) or _without_mail(name).casefold(), (name, called))
    return list(wanted.values()), list(kept_out.values())


def connected_accounts(owner):
    """The mailboxes of this user. One that is switched off is still the one its name stands for."""
    from core.database import EmailAccount, SessionLocal
    from src.owner_identity import auth_disabled, owner_key, record_owner_for

    key = owner_key(record_owner_for(owner))
    if not key and not auth_disabled():
        return []
    try:
        with SessionLocal() as db:
            rows = db.query(EmailAccount.id, EmailAccount.owner, EmailAccount.name, EmailAccount.imap_user,
                            EmailAccount.from_address, EmailAccount.enabled).all()
    except Exception:
        logger.warning('Could not read the connected email accounts', exc_info=True)
        return []
    if key:
        rows = [row for row in rows if owner_key(row.owner) == key]
    elif any(owner_key(row.owner) for row in rows):
        # Without sign-in the email server shows no mailbox once one of them belongs to a user.
        return []
    found = []
    for row in sorted(rows, key=lambda row: not row.enabled):
        mailbox = Mailbox(_label(f'{row.name or row.imap_user} <{row.imap_user or row.from_address or "?"}>'))
        mailbox.address, mailbox.id, mailbox.enabled = row.from_address or '', row.id, bool(row.enabled)
        found.append(mailbox)
    return found


def is_enabled(account):
    return getattr(account, 'enabled', True)


def _without_mail(name):
    return ' '.join(_ANY_ACCOUNT.sub(' ', name).split())


def _undescribed(name):
    described = _DESCRIBED_ACCOUNT.match(name)
    return name[described.end():] if described else name


def accounts_called(name, accounts):
    """The accounts a name can stand for: "Work", "me@work.example", "old Work", "work email"."""
    full = _label(name).casefold()
    wanted = _without_mail(full)
    names = {account: {part.strip().casefold() for part in (*re.split(r'[<>]', account), getattr(account, 'address', ''))
                       if part.strip()} for account in accounts}
    exact = lambda short: [  # noqa: E731
        account for account in accounts if short == account.casefold() or short in names[account]]
    inside = lambda short: [  # noqa: E731
        account for account in accounts if short and any(
            re.search(rf'(?<!\w){re.escape(short)}(?!\w)', long) for long in (account.casefold(), *names[account]))]
    found = exact(full)
    if not found and wanted:
        # With "Work" and "Bob Work Mail", "my work mail account" can be either.
        close = [*exact(wanted), *(inside(full) if full != wanted else ())]
        found = list(dict.fromkeys(close)) or inside(wanted) or exact(_undescribed(full)) or exact(_undescribed(wanted))
    return [account for account in found if is_enabled(account)] or found


class EmailTargets:
    """Where this conversation has shown each email UID, and the mailboxes the user has."""

    def __init__(self, observations=(), reader=None, accounts=()):
        self.accounts = list(accounts)
        self.places = {}
        self.emails = {}
        self.account_ids = {account.id.casefold(): str(account) for account in self.accounts
                            if is_enabled(account) and getattr(account, 'id', '')}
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

    def _named_by(self, user_text):
        """Every mailbox of the user, the names in the request, and the mailboxes a change may reach."""
        shown = (place.account for places in self.places.values() for place in places if place.account)
        known = {}
        for label in (*self.accounts, *self.account_ids.values(), *shown):
            known.setdefault(label.casefold(), label)
        known = list(known.values())
        wanted, kept_out = ([(name, called) for name, called in names if called]
                            for names in named_accounts(user_text, known))
        inside = {label.casefold() for _, called in wanted for label in called}
        outside = {label.casefold() for _, called in kept_out for label in called} - inside
        allowed = {label.casefold() for label in known if is_enabled(label)} - outside
        said = ' and '.join(
            [f'named the account "{name}"' for name, _ in wanted] + [f'kept out the account "{name}"' for name, _ in kept_out])
        return known, said, (allowed & inside if wanted else allowed)

    def outside_named_account(self, args, user_text):
        """An error when the user named one of their mailboxes and the change is for another one.

        "The sign-in in my Google account" may name no mailbox at all, so a name that fits none is no error.
        """
        account = str(args.get('account') or '').strip()
        known, said, allowed = self._named_by(user_text)
        if not account or not said:
            return None
        chosen = self._named_account(account)
        if {label.casefold() for label in accounts_called(chosen, known) or [chosen]} <= allowed:
            return None
        return (f'The user {said}, and this change is for the account "{chosen}", {_UNCHANGED} '
                'Use only emails from the account the user means. If it is not clear which one that is, ask the user.')

    def missing_named_account(self, args, user_text):
        """An error when the user named a mailbox and a change without an account could reach another one."""
        known, said, allowed = self._named_by(user_text)
        if str(args.get('account') or '').strip() or not said:
            return None
        enabled = {label.casefold() for label in known if is_enabled(label)}
        if len(enabled) == 1 and enabled <= allowed:
            return None
        return (f'The user {said}, and this change names no account, {_UNCHANGED} '
                'Pass the account the user means. If it is not clear which one that is, ask the user.')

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
    text = '\n'.join(lines).replace('*', '')
    plan = ' '.join(part.strip() for part in _SENTENCE_END.split(text)[-2:])
    if _PERMANENT_PLAN.fullmatch(plan):
        return f'{user_text}\n{plan}'
    # Only the question itself; the text around it may quote an email.
    parts = [part.strip() for part in _SENTENCE_END.split(re.split(r'\n\s*\n', text)[-1])]
    questions = [part for part in parts if part.endswith('?')]
    # "It asks: delete permanently? I can archive it." quotes a question and asks none.
    if not questions or questions[-1] != parts[-1] and ':' in questions[-1]:
        return user_text
    return f'{user_text}\n{questions[-1]}'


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


AFTER_FAILED_MOVE = ('An email could not be deleted or archived in this turn, so this change was not made. '
                     'Stop and tell the user what failed. Do not try another action or other emails.')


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


def bind_email_change(name, args, *, user_text='', previous_answer='', observations=(), reader=None,
                      reviewed=(), owner=None):
    """Check one proposed email change. Returns ``(args, error)``.

    ``reviewed`` holds the selections the model was asked to check earlier in
    this turn. ``None`` skips that question.

    The returned arguments name the account and folder explicitly, so the mail
    server cannot fall back to its default account.
    """
    tool = canonical_tool(name)
    if tool not in CHANGE_TOOLS or not isinstance(args, dict):
        return args, None
    accounts = connected_accounts(owner) if _ACCOUNT_IN_REQUEST.search(str(user_text or '')) else ()
    targets = EmailTargets(observations, reader, accounts)
    failures = _failed_moves(observations) if tool != 'reply_to_email' else []
    if failures and _after_failure(tool, args, failures, targets, user_text):
        return args, AFTER_FAILED_MOVE
    outside = targets.outside_named_account(args, user_text)
    if outside:
        return args, outside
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
        return args, targets.missing_named_account(args, user_text)
    uids = _uids(args)
    if not uids:
        return args, None
    bound, error = targets.bind(args, uids, user_text)
    # The call may leave the account out, and binding then adds it.
    error = error or targets.outside_named_account(bound, user_text)
    if not error and reviewed is not None and _operation(tool, args) in _REVIEWED:
        error = targets.review(bound, uids, user_text, reviewed)
    return bound, error


def asks_for_reply(user_text, previous_answer='', previous_request=''):
    """Whether the user wants an email answered, now or in the request the assistant just asked about."""
    texts = [str(user_text or '')]
    if str(previous_answer or '').rstrip().endswith('?'):
        texts.append(str(previous_request or ''))
    return not _NO_REPLY.search(texts[0]) and any(_REPLY_ORDER.search(text) for text in texts)


def chat_shows_email(session):
    """Whether the last answer that used tools looked at email."""
    for item in reversed(getattr(session, 'history', None) or ()):
        metadata = item.get('metadata') if isinstance(item, dict) else getattr(item, 'metadata', None)
        turn = metadata.get('clean_v3_turn') if isinstance(metadata, dict) else None
        used = {canonical_tool((call.get('function') or {}).get('name') or '')
                for message in (turn if isinstance(turn, list) else ()) if isinstance(message, dict)
                for call in message.get('tool_calls') or ()}
        if used:
            return bool(used & _READ_TOOLS)
    return False


def _described_sender(email):
    """The address in a description, which ends with the sender the email server printed."""
    described = _DESCRIBED_SENDER.search(email)
    addresses = _ADDRESS.findall(json.loads(described[1])) if described else ()
    return addresses[-1].casefold() if addresses else ''


def senders_of(uid, observations=(), reader=None):
    """Who wrote the emails shown with this UID."""
    emails = EmailTargets(observations, reader).emails
    return {_described_sender(email) for (shown, _place), email in emails.items() if shown == str(uid)} - {''}


def addresses_in(value):
    return {address.casefold() for address in _ADDRESS.findall(str(value or ''))}


def asks_for_separate_email(user_text):
    """Whether the user also wants a new email, besides a reply."""
    return bool(_SEPARATE_EMAIL.search(str(user_text or '')))


def has_reply_subject(args):
    return bool(re.match(r'\s*re\s*:', str(args.get('subject') or ''), re.I))


def reply_as_new_email(name, args, *, observations=(), reader=None, reviewed=(), answered=(), user_text=''):
    """Ask once before a requested reply starts a new conversation.

    ``answered`` holds the people this turn already wrote a reply to. A new email to
    them is fine when the user asked for one and it does not look like the reply.
    """
    tool = canonical_tool(name)
    if tool not in {'send_email', 'draft_email'} or not isinstance(args, dict):
        return None
    to = addresses_in(args.get('to'))
    if to & set(answered):
        selection = ('separate', tool, frozenset(to))
        if selection in reviewed or asks_for_separate_email(user_text) and not has_reply_subject(args):
            return None
        notice = SelectionReview(
            'The reply to this person is already written, so this email was not. If the user also asked for a separate '
            'new email to them, call the tool again with the subject and text of that email. If not, finish.')
        notice.selection = selection
        return notice
    emails = [f'UID {uid} in {place}: {email}'
              for (uid, place), email in EmailTargets(observations, reader).emails.items() if _described_sender(email) in to]
    selection = ('reply', tool, frozenset(to))
    if not emails or selection in reviewed:
        return None
    reply_tool = name.replace(tool, {'send_email': 'reply_to_email', 'draft_email': 'draft_email_reply'}[tool])
    notice = SelectionReview(
        f'The user asked for a reply, and {tool} would start a new conversation, so nothing was written. '
        f'Use {reply_tool} with the uid, account and folder of the email the user means. '
        f'Shown from this person: {"; ".join(emails[-5:])}')
    notice.selection = selection
    return notice
