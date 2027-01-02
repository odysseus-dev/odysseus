"""Which email a proposed change applies to, for every agent engine.

A mail server numbers messages per folder, so the same UID names different
emails in two accounts, and in two folders of one account. A change is bound to
the account and folder in which the conversation actually showed that UID.
"""
from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime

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
_FIELD = re.compile(r'^\s*(UID|Folder|Account|From|Date):\s*(.*?)\s*$')
_SCAN_ROW = re.compile(r'^\s*UID:\s*(\S+)\s{2,}Folder:\s*(.*?)\s*$')
_READ_FIELD = re.compile(r'^\*\*(UID|Folder|Account|From|Subject|Date):\*\*\s*(.*?)\s*$')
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

# "This email" is the one open in the reader.
_MAIL = r"(?:e-?mail|mail|message|courriel|nachricht|correo|mensaje)"
_OPEN_EMAIL = re.compile(
    r"\b(?:this|the\s+(?:open|opened|current)|ce|cet|cette|diese|este)\s+(?:(?:open|current)\s+)?" + _MAIL + r"\b"
    r"|\b(?:delete|remove|trash|archive|junk|move|mark|block|unsubscribe|read|open|summari[sz]e|explain|translate)"
    r"\s+(?:from\s+)?this(?:\s+one)?(?=\s*(?:$|[.,;!?\n])|\s+(?:to|as|permanently|forever|please|now)\b)", re.I)
# All a request may say besides "this email" to be about nothing else. Any other word
# can name another email: "keep this email but delete the invoice".
_ORDER_WORDS = frozenset(
    "please can could would you just now yes ok okay hi hello thanks thank and then also for me my the it its it's is s as "
    "to in into from inbox mailbox delete remove trash bin archive junk spam move put send mark read unread report flag "
    "block sender unsubscribe permanently forever "
    "supprime supprimer supprimez archiver archivez définitivement merci s'il te plaît stp svp "
    "lösche löschen bitte archiviere endgültig danke elimina borra archiva por favor gracias".split())

# "This email from Boss" still describes the open one.
_OPEN_EMAIL_DETAILS = re.compile(
    _OPEN_EMAIL.pattern + r"(?:\s+(?:from|by|about|regarding)(?:\s+(?!(?:and|but|then|also|plus)\b)[^\s.,;!?]+)+)?", re.I)
# Words for emails other than the open one that do not name a subject or sender.
_OTHER_EMAILS = re.compile(
    r"\b(?:e-?mails|mails|messages|courriels|nachrichten|correos|mensajes|others?|them|both|the\s+rest|everything"
    r"|all\s+(?:of|the|my|from)"
    r"|(?:those|these)(?=\s*(?:$|[.,;!?]|(?:and|but|too|from|as\s+well|ones)\b))"
    r"|(?:first|second|third|last|next|previous)\s+(?:one|" + _MAIL + r"))\b", re.I)
# "Delete those" points at the emails in the last answer.
_THOSE_EMAILS = re.compile(
    r"\b(?:those|these|them|both|ces|ceux|celles|diese|sie|esos|estos)\b", re.I)
_LISTED_EMAILS = 40
# The model is shown this much of a subject or sender. Answers are compared with the whole subject.
_SHOWN_LENGTH = 80
# "Delete the last two" counts the emails of the last answer. A word after it
# ("the last two from Bob") names emails in another way.
_COUNTS = {word: number for number, word in enumerate("one two three four five six seven eight nine ten".split(), 1)}
_RANKS = {word: number for number, word in enumerate("first second third fourth fifth sixth seventh eighth ninth tenth".split(), 1)}
_COUNTED = re.compile(
    r"(?<!second )(?<!third )(?<!next )\b(" + '|'.join([*_RANKS, 'last']) + r")(?:\s+(" + '|'.join(_COUNTS) + r"|\d{1,2}))?"
    r"(?:\s+(?:ones?|e-?mails?|mails?|messages?|of\s+(?:them|those|these)))*"
    r"(?=\s*(?:$|[.,;!?\n])|\s+(?:and|as|please|now|permanently|forever|to\s+(?:the\s+)?(?:trash|archive|junk|spam|bin))\b)", re.I)
# Only a count the action itself has: "delete the last one", not "this is the last one".
_COUNT_ORDER = re.compile(
    r"\b(?:delete|remove|trash|erase|archive|junk|move|mark|block|bin|get\s+rid\s+of|throw\s+away|unsubscribe\s+from)"
    r"(?:\s+(?:just|only|also|please|the|my|those|these))*\s+(?=(?:" + '|'.join([*_RANKS, 'last']) + r")\b)", re.I)
# The changes each verb of a count can mean. "Move" and "mark" depend on the words after the count.
_COUNT_VERBS = (
    (re.compile(r"delete|remove|trash|erase|bin|get|throw", re.I), {'delete_email'}),
    (re.compile(r"archive", re.I), {'archive_email'}),
    (re.compile(r"junk", re.I), {'junk'}),
    (re.compile(r"block", re.I), {'block_sender'}),
    (re.compile(r"unsubscribe", re.I), {'unsubscribe_email'}),
)
_COUNT_GOALS = (
    (re.compile(r"\s*(?:to|in|into)\s+(?:(?:the|my)\s+)?(?:trash|bin)\b", re.I), {'delete_email'}),
    (re.compile(r"\s*(?:to|in|into)\s+(?:(?:the|my)\s+)?archive\b", re.I), {'archive_email'}),
    (re.compile(r"\s*(?:as|to|in|into)\s+(?:(?:the|my)\s+)?(?:junk|spam)\b", re.I), {'junk'}),
    (re.compile(r"\s*as\s+read\b", re.I), {'mark_read'}),
    (re.compile(r"\s*as\s+unread\b", re.I), {'mark_unread'}),
)
_COUNT_MORE = re.compile(r"\s*(?:,\s*and|,|and)\s+(?:also\s+)?(?:the\s+)?(?=(?:" + '|'.join([*_RANKS, 'last']) + r")\b)", re.I)
# What may stand around such an order without changing what it counts. Any other word can:
# "in my Work account, delete the first one", "starting from the newest, delete the first two".
_COUNT_FILLER = frozenset(
    "please can could would will you just only also now yes yeah ok okay hi hello hey thanks thank great good perfect nice "
    "and then so i i'd want need like to the my me for go ahead ajax permanently forever trash bin archive junk spam folder "
    "as read unread".split())
# "... and the invoice from Billing" names one more email.
_COUNT_PLUS = re.compile(r"\s*(?:,\s*(?:and|plus)?|and|plus)\s", re.I)
_NAMING_WORDS = frozenset("and plus also the a an my one email mail message from by about".split())
# How a line of an answer can lead up to the subject of an email it lists.
_ENTRY_START = re.compile(
    r"(?:[\s>*_`\"'\u201c\u2018|#\u2022+\[-]|\(?\d+[.)]|\d+\s*\||(?:e-?mail|message)\s*#?\d+\s*[:.\u2013\u2014-]|subject\s*:)*", re.I)
_ENTRY_END = re.compile(
    r"[\s*_`]*(?:$|[\"'\u201d\u2019*_`(\[\])|,;:.\u2013\u2014-]|(?:from|on|at|by|received|sent|dated|uid|in)\b)", re.I)
_FIELD_LINE = re.compile(r"[\s>*_`+\u2022-]*[A-Za-z][\w -]{0,18}[*_`]*:", re.I)
_MAILBOX_WORD = re.compile(r"\b(?:accounts?|inbox(?:es)?|mailbox(?:es)?|folder)\b", re.I)
# An answer that reports changes lists emails that are no longer there to count.
_REPORTS_CHANGE = re.compile(r"\b(?:deleted|archived|moved|removed|trashed|marked|blocked|unsubscribed)\b", re.I)
_ANSWER_CUT = '[Earlier answer shortened for context.]'
_MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
_MONTH = '(?:' + '|'.join(_MONTHS) + ')[a-z]*'
_SHOWN_DAY = re.compile(
    r"\b\d{1,2}(?:st|nd|rd|th)?\.?\s+" + _MONTH + r"\b|\b" + _MONTH + r"\.?\s+\d{1,2}\b"
    r"|\b\d{4}-\d\d-\d\d\b|\b\d{1,2}[/.]\d{1,2}[/.]\d{2,4}\b", re.I)
_SHOWN_TIME = re.compile(r"(?<![\d:+-])\d{1,2}:\d\d(?!\d)|\b\d{1,2}\s*[ap]\.?m\b", re.I)
_LIST_ITEM = re.compile(r"[ \t>]*(?:\d+[.)]|[-*+|#\u2022])")
# Words that say nothing about which email is meant, even if a subject has them too.
_PLAIN_WORDS = _ORDER_WORDS | frozenset(
    "an any anymore more longer no not don't dont doesn't isn't won't can't never need needs needed want wants like get got "
    "getting rid of off out up away right today later soon here there this that these those one ones i'm i'd i'll i've we us "
    "our your he she they his her their be been are was were am do does did done have has had will should may might must go "
    "going make keep leave stop but or if so because since when what which who why how than with without about by at on over "
    "only really very still already again never mind look looks seems think see know tell say said let let's help thing "
    "stuff email e-mail emails mail mails message messages re fw fwd aw the a com org net www http https new old first "
    "second third last next other others all every everything both them same too well ahead good great sure fine done "
    "ich du sie das der die den dem ein eine und oder nicht mehr brauche je tu le la les un une de du des et ou pas plus "
    "el los las una y o no ya".split())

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


def _mail_lookups(turn):
    """The mail lookups of one stored turn, as native messages."""
    found, lookups = [], set()
    for message in turn if isinstance(turn, list) else ():
        if not isinstance(message, dict):
            continue
        calls = [call for call in message.get('tool_calls') or ()
                 if canonical_tool((call.get('function') or {}).get('name') or '') in _READ_TOOLS]
        if calls:
            lookups.update(call.get('id') for call in calls)
            found.append({'role': 'assistant', 'content': None, 'tool_calls': calls})
        elif message.get('role') == 'tool' and message.get('tool_call_id') in lookups:
            found.append(message)
    return found


def stored_email_results(session):
    """The mail lookups of earlier answers, complete and as native messages.

    Long earlier turns reach the model without their tool results. What they
    showed still decides which email a UID means.
    """
    found = []
    for item in getattr(session, 'history', None) or ():
        metadata = item.get('metadata') if isinstance(item, dict) else getattr(item, 'metadata', None)
        found.extend(_mail_lookups(metadata.get('clean_v3_turn') if isinstance(metadata, dict) else None))
    return found


def shown_email_list(turn, answer=''):
    """A short list of the emails one stored turn showed, those named in its answer first and in its order.

    It stands in for tool results that are cut from a long turn, so the model
    does not have to guess which email a UID was.
    """
    targets = EmailTargets(observations_from_messages(_mail_lookups(turn)))
    line = {(uid, place): f'UID {uid}, {place}: {email}' + (
        f', {json.dumps(date, ensure_ascii=False)}' if (date := targets.dates.get((uid, place))) else '')
            for (uid, place), email in targets.emails.items()}
    found, unordered, listed = targets.in_answer(answer)
    named = [line[key] for key in found]
    others = [line[key] for key in targets.emails if key not in found]
    parts = []
    if unordered:
        parts += ['Emails named in that answer. Some have the same subject, and the answer does not tell them apart, '
                  'so this is not the order the user saw. If the user counts them ("the first two"), ask which ones '
                  'they mean:', *named[:_LISTED_EMAILS]]
    elif named and not listed:
        parts += ['Emails named in that answer, in the order it names them:', *named[:_LISTED_EMAILS]]
    elif named:
        # "The first two" counts in the order the user read, not in the order of the search.
        parts += ['Emails listed in that answer, in the order the user saw them:',
                  *(f'{number}. {text}' for number, text in enumerate(named[:_LISTED_EMAILS], 1))]
        if 2 < len(named) <= _LISTED_EMAILS:
            parts.append('The numbers count over all accounts together: "the first two" are 1 and 2, '
                         f'"the last two" are {len(named) - 1} and {len(named)}. This does not hold if the user names '
                         'an account or another order, such as "the first one in Work" or "from the newest".')
    if others and len(named) < _LISTED_EMAILS:
        parts += [f'Other emails seen in that turn, not {"in that list" if listed else "named in the answer"}:' if named else 'Emails seen in that turn:',
                  *others[:_LISTED_EMAILS - len(named)]]
    left = len(named) + len(others) - _LISTED_EMAILS
    if left > 0:
        parts.append(f'{left} more not listed.')
    return '\n'.join(parts)


def _entry_style(line):
    """How a line of an answer marks a list entry. Plain text is none."""
    start = _ENTRY_START.match(line)[0]
    if 'subject' in start.casefold():
        return 'subject'
    if re.search(r'\d', start):
        return 'number'
    text = line.lstrip(' \t>')
    if text.startswith('|'):
        return 'table'
    if text.startswith('#'):
        return 'heading'
    if re.match(r'(?:[-+\u2022]|\*)\s', text):
        return 'bullet'
    return 'bold' if text.startswith(('**', '__')) else ''


def _indent(line):
    return len(line) - len(line.lstrip(' \t>'))


def _listed(named, answer, accounts):
    """``{key: offsets}`` for the emails that are entries of the one list an answer has, or nothing.

    ``named`` maps emails to subjects. Emails with one subject share the offsets of all their entries.
    An email the text around the list mentions is no entry. Anything that makes
    the count doubtful, such as a second list or an entry that is not a shown
    email, gives nothing: then "the last two" cannot be checked.
    """
    lines = str(answer or '').splitlines()
    subjects = {}
    for key, subject in named.items():
        subjects.setdefault(tuple(re.sub(r'[*_`]', ' ', subject).casefold().split()), []).append(key)
    entries = {}
    taken = set()
    for subject in sorted(subjects, key=lambda words: -len(' '.join(words))):
        pattern = re.compile(r'[\s*_`]+'.join(map(re.escape, subject)) + r'(?!\w)', re.I)
        for number, line in enumerate(lines):
            start = _ENTRY_START.match(line).end()
            match = pattern.match(line, start)
            style = _entry_style(line)
            if style and number not in taken and match and _ENTRY_END.match(line, match.end()):
                taken.add(number)
                entries.setdefault(style, {}).setdefault(subject, []).append(number)
    if not entries:
        return {}
    order = ('number', 'heading', 'table', 'bullet', 'bold', 'subject')
    style = max(order, key=lambda name: (len(entries.get(name, ())),
                                         sum(map(len, entries.get(name, {}).values())), -order.index(name)))
    places = {number: subject for subject, numbers in entries[style].items() for number in numbers}
    # Every email is listed once, and emails with one subject once each.
    if any(len(numbers) != len(subjects[subject]) for subject, numbers in entries[style].items()):
        return {}
    if style == 'number' and not re.match(r'\D*1\b', lines[min(places)]):
        return {}
    first, indents = min(places), {_indent(lines[number]) for number in places}
    names = {part.strip().casefold() for account in accounts for part in re.split(r'[<>]', account) if part.strip()}
    for number in range(first + 1, len(lines)):
        line = lines[number]
        text = line.strip()
        # One "Subject:" line per email needs no other marks.
        if style == 'subject' or not text or number in places or not re.search(r'\w', text):
            continue
        heading = text.startswith('#') or re.fullmatch(r'(?:\*\*|__).+(?:\*\*|__):?', text) or (
            text.endswith(':') and not lines[number - 1].strip())
        same = style == _entry_style(line) and _indent(line) in indents
        if not (heading or same):
            continue
        if _FIELD_LINE.match(line) and not text.rstrip('*_').endswith(':'):
            continue
        plain = text.strip('*_#: ').casefold()
        if _MAILBOX_WORD.search(plain) or any(re.search(rf'(?<!\w){re.escape(name)}(?!\w)', plain) for name in names):
            continue
        if re.fullmatch(r'(?:body|content|message|text|preview|summary|total\b.*)', plain):
            continue
        return {}
    starts = [0]
    for line in str(answer).splitlines(keepends=True):
        starts.append(starts[-1] + len(line))
    return {key: [starts[number] for number in sorted(numbers)]
            for subject, numbers in entries[style].items() for key in subjects[subject]}


def _positions(found, unordered, listed):
    """The emails each entry of a list can be, from top to bottom.

    That is one email, or all with its subject if the answer does not tell them apart.
    """
    entries = {}
    for key in found:
        for offset in listed[key]:
            entries.setdefault(offset, []).append(key)
    return [tuple(keys) if keys[0] in unordered else (keys[listed[keys[0]].index(offset)],)
            for offset, keys in sorted(entries.items())]


def _shows_date(line, date):
    """Whether a line of an answer gives this date, as far as it gives a day and a time."""
    day, time = _SHOWN_DAY.search(line), _SHOWN_TIME.search(line)
    if not (day or time):
        return False
    if day and not re.search(
            rf"\b0?{date.day}(?:st|nd|rd|th)?\.?\s+{_MONTHS[date.month - 1]}|\b{_MONTHS[date.month - 1]}[a-z]*\.?\s+0?{date.day}\b"
            rf"|\b{date:%Y-%m-%d}\b|\b0?{date.day}[/.]0?{date.month}[/.]|\b0?{date.month}/0?{date.day}/", line, re.I):
        return False
    half, minutes = 'ap'[date.hour >= 12], f'{date.minute:02}'
    return not time or bool(re.search(
        rf"(?<![\d:+-])0?{date.hour}:{minutes}(?!\d)(?!(?::\d\d)?\s*[ap]\.?m\b)"
        rf"|(?<![\d:])0?{date.hour % 12 or 12}{':' + minutes if date.minute else '(?::00)?'}(?::\d\d)?\s*{half}\.?m\b", line, re.I))


def _parsed_date(text):
    for parse in (parsedate_to_datetime, datetime.fromisoformat):
        try:
            return parse(str(text or '').strip())
        except (TypeError, ValueError, IndexError):
            continue
    return None


def _answer_order(named, answer, dates, listed):
    """``(keys, unordered)``: the emails in the order an answer lists them.

    A list item counts before a mention in the text around it. Emails that
    share a subject are told apart by the UID or the date the answer shows.
    ``unordered`` holds those for which that fails. ``listed`` gives the
    places of list entries that are already known.
    """
    answer = str(answer or '')
    plain = re.sub(r'[*_`]', ' ', answer)

    def offset(pattern):
        hits = [match.start() for match in re.finditer(pattern, plain, re.I)]
        items = [hit for hit in hits if _LIST_ITEM.match(answer, answer.rfind('\n', 0, hit) + 1)]
        return (items or hits or [None])[0]

    def dated(date):
        date = _parsed_date(date)
        if date is None:
            return None
        lines = [match.start() for match in re.finditer(r'[^\n]+', answer) if _shows_date(match[0], date)]
        # A second line with the same time can be text of another email.
        return lines[0] if len(lines) == 1 else None

    subjects = {key: tuple(re.sub(r'[*_`]', ' ', subject).casefold().split()) for key, subject in named.items()}
    places, unordered = {}, set()
    # Longest first, so "Weekly Deals" is not found inside "Weekly Deals 1".
    for subject in sorted(set(subjects.values()), key=lambda words: -len(' '.join(words))):
        pattern = r'(?<!\w)' + r'[^\S\n]+'.join(map(re.escape, subject)) + r'(?!\w)'
        same = [key for key in subjects if subjects[key] == subject]
        at = listed[same[0]][0] if same[0] in listed else offset(pattern)
        at = len(answer) if at is None else at
        places.update(dict.fromkeys(same, at))
        if len(same) > 1:
            for find in (lambda key: offset(rf'\buid\W{{0,4}}{re.escape(key[0])}(?!\w)'), lambda key: dated(dates.get(key))):
                own = {key: find(key) for key in same}
                if None not in own.values() and len(set(own.values())) == len(same):
                    places.update(own)
                    break
            else:
                unordered.update(same)
        plain = re.sub(pattern, lambda match: '\0' * len(match[0]), plain, flags=re.I)
    return sorted(named, key=places.get), unordered


def _plain_words(text):
    return re.findall(r"[^\W_]+(?:['-][^\W_]+)*", text.casefold())


def _counted(text, total, known, operation):
    """``(positions, named)``: what "delete the last two" means in a list.

    "Archive the first one and delete the last two" counts other emails for each
    action, so only the counts of ``operation`` apply. If no verb fits it, all do.
    ``named`` holds the words for other emails the request adds. ``known`` are
    the words of the shown emails. Nothing if the request says anything else,
    since that can change which emails are counted.
    """
    text = _OPEN_EMAIL.sub(' ', str(text or '').replace('\u2019', "'"))
    orders, end = [], 0
    for order in _COUNT_ORDER.finditer(text):
        if not _COUNT_FILLER.issuperset(_plain_words(text[end:order.start()])):
            return None, set()
        wanted, end = set(), order.end()
        while match := _COUNTED.match(text, end):
            word, count = match[1].casefold(), (match[2] or '').casefold()
            number = _COUNTS.get(count) or int(count or 1)
            if not 0 < number <= total or (count and word not in {'first', 'last'}) or _RANKS.get(word, 1) > total:
                return None, set()
            if word == 'last':
                wanted.update(range(total - number, total))
            else:
                wanted.update(range(number) if word == 'first' else [_RANKS[word] - 1])
            end = match.end()
            more = _COUNT_MORE.match(text, end)
            if not more:
                break
            end = more.end()
        else:
            # "Delete the last two from Bob" names them in another way.
            return None, set()
        means = next((changes for verb, changes in _COUNT_VERBS if verb.match(order[0])), None) or next(
            (changes for goal, changes in _COUNT_GOALS if goal.match(text, end)), {operation})
        orders.append((means, wanted))
    fitting = [positions for means, positions in orders if operation in means]
    wanted = set().union(*(fitting or [positions for _, positions in orders]))
    rest = text[end:]
    if _COUNT_FILLER.issuperset(_plain_words(rest)):
        return wanted or None, set()
    named = _telling_words(rest)
    if (_COUNT_PLUS.match(rest) and named and named <= known
            and all(word in _NAMING_WORDS or _telling_words(word) for word in _plain_words(rest))):
        return wanted or None, named
    return None, set()


def _in_answer(subject, answer):
    """Whether an answer names an email by its subject."""
    # Line by line: a subject does not run on into the number of the next list item.
    plain = re.sub(r'(?:[^\S\n]|[*_`])+', ' ', str(answer or ''))
    subject = re.sub(r'[\s*_`]+', ' ', subject).strip()
    return bool(subject and re.search(rf'(?<!\w){re.escape(subject)}(?!\w)', plain, re.I))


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
    """Yield (uid, Place, "subject" from sender, address, date, subject) from the lines the email server writes, never from mail text."""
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
            yield row['UID'], Place(_label(account), row.get('Folder') or folder), _describe(row), _sender(row), row.get('Date') or '', _subject(row)


def _sender(row):
    addresses = re.findall(r'[^\s<>()]+@[^\s<>()]+', str(row.get('From') or ''))
    return addresses[-1].casefold() if addresses else ''


def _subject(row):
    return re.sub(r'\s+', ' ', str(row.get('Subject') or '')).strip()


def _describe(row):
    subject = _subject(row)[:_SHOWN_LENGTH]
    sender = re.sub(r'\s+', ' ', str(row.get('From') or '')).strip()[:_SHOWN_LENGTH]
    return (json.dumps(subject, ensure_ascii=False) if subject else 'subject not shown') + (
        f' from {json.dumps(sender, ensure_ascii=False)}' if sender else '')


class EmailTargets:
    """Where this conversation has shown each email UID."""

    def __init__(self, observations=(), reader=None):
        self.places = {}
        self.emails = {}
        self.subjects = {}
        self.dates = {}
        self.senders = {}
        self.open = None
        self.account_ids = {}
        self.observations = list(observations)
        for seen in self.observations:
            if not seen.ok:
                continue
            if seen.tool == 'list_email_accounts':
                for name, address, account_id in _ACCOUNT_ROW.findall(seen.text):
                    self.account_ids[account_id.casefold()] = _label(f'{name} <{address}>')
            elif seen.tool in _READ_TOOLS:
                for uid, place, email, sender, date, subject in _rows(seen):
                    self.places.setdefault(uid, set()).add(place)
                    self.emails[uid, place] = email
                    self.subjects[uid, place] = subject
                    if date:
                        self.dates[uid, place] = date[:40]
                    self.senders[uid, place] = sender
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
                self.subjects[fields['Message UID'], place] = _subject(fields)
                self.open = fields['Message UID'], place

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


    def _open_email(self):
        uid, place = self.open
        return f'UID {uid}: {self.emails[uid, place]}, in {place}'

    def bind_open(self, args, uids):
        """Return ``(args, error)`` for a request about the email open in the reader."""
        uid, place = self.open
        account = str(args.get('account') or '').strip()
        folder = str(args.get('folder') or '').strip()
        if (uids != [uid]
                or account and place.account and self._named_account(account).casefold() != place.account.casefold()
                or folder and folder.casefold() != place.folder.casefold()):
            return args, (f'The user means the email that is open in the reader, {_UNCHANGED} '
                          f'Use only that one: {self._open_email()}.')
        bound = {**args, 'folder': place.folder}
        if place.account:
            bound['account'] = place.account
        return bound, None

    def not_named(self, args, uids, user_text):
        """Refuse other emails for a request that mentions the open one but not them.

        The subject or sender has to share a word with the request: "the invoice
        from Billing" names an invoice, "I don't need it anymore" names nothing.
        """
        request = _OPEN_EMAIL_DETAILS.sub(' ', str(user_text or ''))
        if _OTHER_EMAILS.search(request):
            return None
        place = Place(str(args.get('account') or ''), str(args.get('folder') or ''))
        words = _telling_words(request) - self._account_words()
        others = [uid for uid in uids if (uid, place) != self.open and not _named_by_user(uid, user_text)
                  and not words & _telling_words(self.emails.get((uid, place)))]
        if not others:
            return None
        return (f'The request mentions the email that is open in the reader and does not name UID {", ".join(others)} '
                f'in {place}, {_UNCHANGED} The open email is {self._open_email()}. If the user means that one, select '
                'only that one. If not, ask the user which email they mean.')

    def _differs(self, uids, place):
        """The selected emails whose sender is not the one most of them share."""
        senders = {uid: self.senders.get((uid, place)) for uid in uids}
        known = [sender for sender in senders.values() if sender]
        common = max(set(known), key=known.count, default='')
        if known.count(common) * 2 <= len(known):
            return []
        return [uid for uid, sender in senders.items() if sender and sender != common]

    def _named_in(self, answer):
        """``{key: subject}`` for the shown emails an answer names, with the subject as it gives it."""
        named = {key: subject for key, subject in self.subjects.items() if _in_answer(subject, answer)}
        whole = tuple(named.values())
        for key, subject in self.subjects.items():
            # An answer based on a shortened turn can only know the start of a long subject.
            start = subject[:_SHOWN_LENGTH].strip()
            if (key not in named and start != subject and _in_answer(start, answer)
                    and not any(other.startswith(start) for other in whole)):
                named[key] = start
        return named

    def in_answer(self, answer):
        """``(keys, unordered, listed)`` for the shown emails an answer names, in its order.

        ``listed`` gives the places of the entries if the answer has one list. The keys
        are then those entries, without the emails that only the text around it mentions.
        """
        named = self._named_in(answer)
        listed = _listed(named, answer, {place.account for _, place in self.emails})
        if listed:
            named = {key: subject for key, subject in named.items() if key in listed}
        found, unordered = _answer_order(named, answer, self.dates, listed)
        return found, unordered, listed

    def _account_words(self):
        """Words that name a mailbox. "In my Work account" names no email from work.example."""
        return set().union(*(_telling_words(place.account) for _, place in self.emails))

    def miscounted(self, args, uids, user_text, previous_answer, operation):
        """Refuse emails other than the ones the user counted in the last answer."""
        opening = str(previous_answer or '').strip().split('\n', 1)[0]
        if _ANSWER_CUT in str(previous_answer or '') or _REPORTS_CHANGE.search(opening) or not _COUNT_ORDER.search(str(user_text or '')):
            return None
        found, unordered, listed = self.in_answer(previous_answer)
        if len(found) < 2 or not (listed or unordered):
            return None
        known = set().union(*map(_telling_words, self.emails.values())) - self._account_words()
        wanted, words = _counted(user_text, len(found), known, operation)
        if not wanted:
            return None
        place = Place(str(args.get('account') or ''), str(args.get('folder') or ''))
        selected = [uid for uid in uids if not _named_by_user(uid, user_text)
                    and not ((uid, place) == self.open and mentions_open_email(user_text))
                    and not words & _telling_words(self.emails.get((uid, place)))]
        positions = _positions(found, unordered, listed) if listed else []
        counted = Counter(positions[index] for index in sorted(wanted)) if listed else {}
        wrong = [uid for uid in selected if listed and not any((uid, place) in keys for keys in counted)]
        if wrong:
            # Emails the answer does not tell apart are still clear if the user counts all of them.
            emails = [f'UID {uid}, in {shown}: {self.emails[uid, shown]}'
                      for keys, count in counted.items() if count == len(keys) for uid, shown in keys]
            unclear = [f'{count} of these, which the answer does not tell apart, so ask the user which: ' + ' or '.join(
                           f'UID {uid}, in {shown}: {self.emails[uid, shown]}' for uid, shown in keys)
                       for keys, count in counted.items() if count < len(keys)]
            return (f'The user counts the emails in the list of your last answer, {_UNCHANGED} UID {", ".join(wrong)} in '
                    f'{place} is not one of them. Counted over all accounts, they are: ' + '; '.join(emails + unclear)
                    + '. Use only these, with one call per account. If the user can mean others, ask them.')
        if selected and not listed or any(
                (uid, place) in keys and count < len(keys) for uid in selected for keys, count in counted.items()):
            return SelectionReview(
                f'Check the selection first, {_UNCHANGED} The user counts the emails of your last answer, but it does '
                'not tell emails with the same subject apart. Ask the user which ones they mean. Send the same call '
                'again only if the dates settle it.')
        return None

    def _not_in_answer(self, uids, place, user_text, previous_answer):
        """The selected emails the last answer left out, if "those" points at that answer."""
        if not _THOSE_EMAILS.search(str(user_text or '')):
            return []
        found = self.in_answer(previous_answer)[0]
        return [uid for uid in uids if found and (uid, place) in self.emails and (uid, place) not in found
                and not _named_by_user(uid, user_text)]

    def review(self, args, uids, user_text, reviewed, previous_answer=''):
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
        unnamed = self._not_in_answer(uids, place, user_text, previous_answer)
        if not (elsewhere or unnamed) or not place.account:
            return None
        emails = '; '.join(f'UID {uid}: {self.emails.get((uid, place), "subject not shown")}' for uid in uids)
        reason = 'Another account has emails with the same UIDs. ' if elsewhere else ''
        hints = f'Your last answer did not list UID {", ".join(unnamed)}. ' if unnamed else ''
        if differs := self._differs(uids, place):
            hints += f'Not from the same sender as the others: UID {", ".join(differs)}. '
        if self.open and self.open != (uids[0], place):
            hints += f'Open in the reader is another email, {self._open_email()}. '
        notice = SelectionReview(
            f'Check the selection first, {_UNCHANGED} {reason}'
            f'This call selects, in {place}: {emails}. Compare each one with what the user asked for. {hints}'
            'If all of them are right, send the same call again. If not, send it with only the right uids.')
        notice.selection = selection
        return notice


def mentions_open_email(text):
    return bool(_OPEN_EMAIL.search(str(text or '')))


def _means_open_email(text):
    """Whether the request is about the open email and names nothing else."""
    text = str(text or '')
    rest = _OPEN_EMAIL.sub(' ', text).casefold().replace('\u2019', "'")
    return mentions_open_email(text) and _ORDER_WORDS.issuperset(re.findall(r"[^\W_]+(?:'[^\W_]+)*", rest))


def _telling_words(text):
    words = re.findall(r"[^\W_]+(?:['-][^\W_]+)*", str(text or '').casefold().replace('\u2019', "'"))
    return {word.removesuffix("'s").rstrip('s') or word for word in words
            if len(word) > 1 and word not in _PLAIN_WORDS}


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
        return args, AFTER_FAILED_MOVE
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
    if targets.open and _means_open_email(user_text):
        return targets.bind_open(args, uids)
    bound, error = targets.bind(args, uids, user_text)
    if not error and targets.open and mentions_open_email(user_text):
        error = targets.not_named(bound, uids, user_text)
    if not error and tool != 'reply_to_email':
        error = targets.miscounted(bound, uids, user_text, previous_answer, _operation(tool, args))
        if isinstance(error, SelectionReview):
            place = Place(str(bound.get('account') or ''), str(bound.get('folder') or ''))
            error.selection = (place.account.casefold(), place.folder.casefold(), frozenset(uids))
            if reviewed is None or any(error.selection[:2] == seen[:2] and error.selection[2] <= seen[2] for seen in reviewed):
                error = None
    if not error and reviewed is not None and _operation(tool, args) in _REVIEWED:
        error = targets.review(bound, uids, user_text, reviewed, previous_answer)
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
