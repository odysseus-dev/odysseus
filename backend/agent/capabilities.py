"""Request capability resolution. Presentation never supplies execution authority.

The owner/policy and validated execution context define the ceiling. Intent only
selects within it. Sensitive operation classes always require exact approval.
"""
from dataclasses import dataclass, replace
import json
import re

from src.email_targets import connected_accounts, is_enabled, named_accounts
from src.turn_contract import canonical_tool
from src.tool_capabilities import (
    ToolEffect, capabilities_for_action,
    _PRIVATE_ACTION_READS, _PRIVATE_ACTION_WRITES, _action_from_content,
)

WORKSPACE_TOOLS = frozenset({'bash', 'python', 'read_file', 'write_file', 'edit_file',
    'apply_patch', 'todowrite', 'grep', 'glob', 'ls', 'get_workspace', 'manage_bg_jobs'})
EXACT_WORKSPACE_WRITERS = frozenset({'write_file', 'edit_file', 'apply_patch'})
EXACT_PROPOSAL_WRITERS = EXACT_WORKSPACE_WRITERS | {'create_document'}
SENSITIVE_ADMIN_TOOLS = frozenset({'manage_tokens', 'manage_endpoints', 'manage_settings',
                                   'manage_mcp', 'manage_webhooks'})
HIGH_EFFECTS = frozenset({ToolEffect.EXTERNAL_SIDE_EFFECT, ToolEffect.DESTRUCTIVE,
                         ToolEffect.ADMIN_CHANGE})
# These are existing brokered product paths. Arbitrary egress stays approvable.
BROKERED_EGRESS = frozenset({'web_fetch', 'pdf_extract', 'generate_image', 'edit_image',
    'ai_edit_image', 'plan_edit', 'trigger_research', 'chat_with_model', 'ask_teacher'})


# Typographic quotes are keyboard defaults, not a different instruction.
# Folding them does not by itself decide whether an operation was requested.
_QUOTE_TRANSLATION = str.maketrans({
    "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'",
    "\u2032": "'", "\uff07": "'",
    "\u201c": '"', "\u201d": '"', "\u201e": '"',
    "\u2013": "-", "\u2014": "-",
})


def normalize_request_text(text):
    return str(text or "").translate(_QUOTE_TRANSLATION)


def routing_surface(text):
    """Normalized request with quoted and pasted spans removed.

    Negations stay in the text. An operation resolver has to see what they govern.
    """
    text = normalize_request_text(text)
    text = re.sub(r'```[\s\S]*?```|"[^"\n]*"|(?<!\w)\'[^\'\n]*\'', ' ', text)
    return re.sub(r'(?m)^\s*>.*$', ' ', text)


def presentation_text(text):
    """Drop quoted/pasted instructions and prohibited clauses for routing only."""
    text = routing_surface(text)
    return re.sub(r"\b(?:do not|don't|dont|never|without)\b[^.;\n]*", ' ', text, flags=re.I)


def workspace_presentation(text):
    """Small D9 trigger: action plus code target, or an explicit workspace path."""
    text = presentation_text(text)
    if _EXPLANATION.match(text):
        return False
    action = re.search(r'\b(?:inspect|read|write|edit|create|check|list|fix|correct|update|refactor|implement|run|test|debug|wire'
                       r'|extract|convert|parse)\b', text, re.I)
    target = re.search(r'\b(?:code|files?|folders?|directory|implementation|tests?|pytest|unittest|function|parser|helper|class|repo|workspace|README'
                       r')\b'
                       r'|[\w/]+\.(?:py|js|ts|md|txt|csv|html|ya?ml|json|go|rs|pdf|docx?|xlsx?|sql|sh|toml|ipynb|css|log)\b', text, re.I)
    return bool(action and target)


# High-impact email operations keep distinct identities. Each is offered only
# when the request's own words name that operation; one verb never opens the family.
HIGH_IMPACT_EMAIL = frozenset({'send_email', 'reply_to_email', 'delete_email', 'archive_email',
                               'block_sender', 'bulk_email', 'unsubscribe_email'})
EMAIL_READ_TOOLS = frozenset({'list_email_accounts', 'list_emails', 'search_emails', 'read_email'})
EMAIL_DRAFT_TOOLS = frozenset({'draft_email', 'draft_email_reply', 'ai_draft_email_reply'})
_SEND_VERB = r'\b(?:send|deliver|forward)\b|发送|发出|寄出'
_REPLY_VERB = r'\b(?:repl(?:y|ies|ying)|respond(?:ing)?|write\s+back)\b'
_DRAFT_VERB = r'\b(?:draft|drafts|drafting|compose|prepare)\b'
# Explicit use of the mail service, as opposed to a code noun ("the email validator").
_EMAIL_USE = (
    r'\b(?:e-?mail|mail)\s+(?:me|us|it|them|him|her|[\w.+-]+@[\w.-]+\.\w+|the\s+(?:results?|report|output|summary|logs?|diff))\b'
    r'|\b(?:send|forward|deliver|share)\b[^.;\n]{0,80}?\b(?:by|via|over|through|with)\s+(?:e-?mail|mail)\b'
    r'|\b(?:send|forward)\b[^.;\n]{0,80}?\bto\s+[\w.+-]+@[\w.-]+\.\w+'
)
_EMAIL_READ_USE = (r'\b(?:check|read|search|list|find|show|summari[sz]e|look\s+(?:in|through|at))\b'
                   r'[^.;\n]{0,40}\b(?:my\s+(?:inbox|e-?mails?|mail)|inbox)\b')


# Sensitive administration is approvable only for the subject the request names.
_ADMIN_SUBJECT = {
    'manage_tokens': r'\btokens?\b|\bapi\s+keys?\b|\bcredentials?\b',
    'manage_endpoints': r'\bendpoints?\b|\bproviders?\b|\bmodel\s+servers?\b',
    'manage_settings': r'\bsettings?\b|\bpreferences?\b|\bconfig(?:uration)?\b',
    'manage_mcp': r'\bmcp\b',
    'manage_webhooks': r'\bwebhooks?\b',
}


def admin_subject_named(tool, text):
    pattern = _ADMIN_SUBJECT.get(tool)
    return bool(pattern and re.search(pattern, presentation_text(text), re.I))


_DESTRUCTIVE_VERB = (r'\b(?:delete|remove|erase|discard|trash|clear|purge|wipe|drop|cancel|archive|forget'
                    r'|unsubscribe|revoke)\b')
# Remembering, recording, summarizing, or drafting names the content to produce.
# The verbs inside that content are not a second instruction.
_CONTENT_REQUEST = (r'(?:add|create|write|make|draft|compose|save|remember|remind|note|jot|log|record'
                    r'|summari[sz]e)')


def _instruction_text(text):
    """The instruction part of a request: the content of a note, task or message is not one."""
    t = presentation_text(text).split(':', 1)[0]
    if re.match(r'\s*(?:please\s+)?' + _CONTENT_REQUEST + r'\b', t, re.I):
        t = re.split(r'\b(?:to|that|saying|asking|telling|about|which)\b', t, maxsplit=1, flags=re.I)[0]
    return t


def email_service_intent(text):
    """True when the request itself asks to use the mail service."""
    t = presentation_text(text)
    return bool(re.search(_EMAIL_USE, t, re.I) or re.search(_EMAIL_READ_USE, t, re.I))


# ---------------------------------------------------------------------------
# Clause resolution shared by the email and shell recognizers.
#
# A request is split into sentences and a sentence into clauses. A clause can
# justify an operation only when it is a positive instruction to the assistant:
# not negated, not the user's own action, not a noun, and not content that the
# request asks to be stored, drafted, summarized or translated.
_POLITE = (r'(?:please\s+|can\s+you\s+|could\s+you\s+|would\s+you\s+|help\s+me\s+|'
           r'i\s+(?:need|want)\s+you\s+to\s+)?')
_SENTENCE_SPLIT = re.compile(r'[;!?\n。；！？]|\.(?=\s|$)')
_CLAUSE_SPLIT = re.compile(
    r',?\s+(?:and|then|also|after\s+that)\s+|,\s+|[，、]|\s*(?:然后|之后|并且)\s*', re.I)
_LEAD = r'\s*' + _POLITE + r'(?:just\s+|only\s+|also\s+)?'
# Storing words: everything after the verb, to the end of the sentence, is the
# stored content. "Remind me to call mom, then send the report" stores that
# whole text. A separate sentence still asks for its own operation.
_STORE = (r'remember|remind\b|note(?=\s*:|\s+(?:that|to\s+self|down))|jot\s+(?:down|that)|log\s+(?:that|this)'
          r'|record\s+(?:that|this|the\s+fact)'
          r'|(?:add|create|make|save|set)\s+(?:a\s+|an\s+|the\s+)?(?:note|reminder|task|to-?do)s?')
# Producing words: only the clause itself is content. "Draft a reply, then send
# it" still asks, in its second clause, to send.
_PRODUCE = (r'draft|compose|prepare|summari[sz]e|translate|proofread|rewrite|paraphrase|critique'
            r'|write\s+(?:an?\s+)?(?:e-?mail|mail|message|reply|note|reminder|letter)')
_STORE_LEAD = re.compile(_LEAD + r'(?:' + _STORE + r')', re.I)
_PRODUCE_LEAD = re.compile(_LEAD + r'(?:' + _PRODUCE + r')\b', re.I)
# A colon after such a verb introduces pasted or composed content to the end of the request.
_CONTENT_COLON = re.compile(r':(?!//)(?=\s|$)')
_CONTENT_MARKER = re.compile(
    r'\b(?:saying|says|that|asking|telling|stating|mentioning'
    r'|with\s+the\s+(?:message|sentence|text)|containing(?:\s+the\s+sentence)?)\b', re.I)
# A request to explain or describe is not a request to perform.
_EXPLANATION = re.compile(
    r'\s*' + _POLITE + r'(?:(?:tell|show|teach)\s+me\s+(?:how|what|why)\b|walk\s+me\s+through\b'
    r'|(?:how|what|why|explain|describe|define|clarify)\b)', re.I)
_USER_QUESTION = re.compile(r'\s*(?:should|can|could|would|do|did|will|shall)\s+i\b', re.I)
# A negation governs a verb when it is still the nearest operator in front of that verb.
_NEGATION_CORE = re.compile(
    r"\b(?:do\s+not|don't|dont|never|without|avoid|rather\s+than|instead\s+of|no\s+need\s+to"
    r"|make\s+sure\s+(?:you\s+)?not\s+to|make\s+sure\s+(?:you\s+)?(?:do\s+not|don't|dont)|not\s+to)\b"
    r"|\bno\s+(?=send(?:ing)?|deliver(?:ing)?|reply(?:ing)?|delet(?:e|ing)|archive|forward(?:ing)?)\b"
    r"|\bnot\b(?:\s+\w+){0,2}\s*$",
    re.I)
_NEGATION = re.compile(
    _NEGATION_CORE.pattern
    + r"|\b(?:skip(?:ping)?|hold(?:ing)?\s+off(?:\s+on)?|refrain\s+from|leave\s+out)\b"
    # The Chinese verbs below are in _SEND_VERB, so their negators belong here.
    + r"|不要|请勿|切勿|勿|别|不用|无需|不必|不需要|先别|不能|不可以|禁止|不想|没有必要|不再?$",
    re.I)
# The user is the agent only when that phrase sits immediately in front of the verb.
# "I want to send" asks for help sending, so it is not listed.
_USER_AGENT = re.compile(
    r"\b(?:i'll|i\s+will|i\s+shall|i\s+can|i\s+am\s+going\s+to|i'm\s+going\s+to"
    r"|let\s+me|for\s+me\s+to|so\s+(?:that\s+)?i\s+can|when\s+to|we'll|we\s+will"
    r"|(?!you\b)[\w']+(?:'ll|\s+will))"
    r"(?:\s+\w+){0,3}\s*$"
    r"|(?:我自己|我来|我会|我将|我再|我稍后|稍后我|之后我|由我)[一-鿿]{0,2}$",
    re.I)
# "send it myself" keeps the action with the user; "send it to myself" does not.
_USER_OWN_AFTER = re.compile(
    r"^(?:\s+(?!to\b|for\b)[\w'@.-]+){0,3}?\s+(?:by\s+myself|on\s+my\s+own|myself)\b", re.I)
_NOUN_BEFORE = re.compile(r"\b(?:the|a|an|that|this|any|my|your|its|their|no)\s+$", re.I)
_EMAIL_MUTATIONS = (
    (r'\b(?:delete|remove|trash|discard|erase)\b', 'delete_email'),
    (r'\barchive\b', 'archive_email'),
    (r'\bunsubscribe\b', 'unsubscribe_email'),
    (r'\bblock\b', 'block_sender'),
)


def _sentences(text):
    return [part.strip() for part in _SENTENCE_SPLIT.split(text) if part and part.strip()]


def _clauses(text):
    return [part.strip() for part in _CLAUSE_SPLIT.split(text) if part and part.strip()]


def _requested(clause, match, *, negation=_NEGATION, noun_ok=False):
    """True when this verb is a positive instruction to the assistant.

    Not negated, not the user's own action (before or after the verb), and not
    a noun ("skip the send"). A reply selects the reply operation as a noun too
    ("send the reply"), so that caller passes ``noun_ok``.
    """
    before, after = clause[:match.start()], clause[match.end():]
    return not (negation.search(before) or _USER_AGENT.search(before)
                or _USER_OWN_AFTER.match(after) or (not noun_ok and _NOUN_BEFORE.search(before)))


def _operation_clauses(surface):
    """The clauses that can justify an operation, in request order.

    Explanations and questions about the user's own action justify nothing.
    Storing words swallow the rest of their sentence. Content after a colon that
    follows a storing or producing verb is pasted or composed text to the end of
    the request. The words after a content marker are the text being produced.
    """
    for sentence in _sentences(surface):
        if _EXPLANATION.match(sentence) or _USER_QUESTION.match(sentence):
            continue
        content_tail = False
        colon = _CONTENT_COLON.search(sentence)
        if colon:
            lead = (_clauses(sentence[:colon.start()]) or [""])[-1]
            if _STORE_LEAD.match(lead) or _PRODUCE_LEAD.match(lead):
                sentence, content_tail = sentence[:colon.start()], True
        for clause in _clauses(sentence):
            if _STORE_LEAD.match(clause):
                break
            if _USER_QUESTION.match(clause) or _PRODUCE_LEAD.match(clause):
                continue
            yield _CONTENT_MARKER.split(clause, maxsplit=1)[0]
        if content_tail:
            return


def email_mutation_scope(text):
    """High-impact email operations the request itself asks the assistant to perform.

    Each clause justifies only the operation its own positive words request.
    A draft, reminder, note, pasted text, or quoted sentence can name send or
    delete without authorizing that operation. A later clause or sentence that
    really asks for it still does. If a clause does not reliably request the
    operation, it is not approvable.
    """
    scope, send, reply = set(), False, False
    for head in _operation_clauses(routing_surface(text)):
        reply_match = re.search(_REPLY_VERB, head, re.I)
        if reply_match and _requested(head, reply_match, noun_ok=True):
            reply = True
        send_match = re.search(_SEND_VERB, head, re.I) or re.search(_EMAIL_USE, head, re.I)
        if send_match and _requested(head, send_match):
            send = True
        for verbs, tool in _EMAIL_MUTATIONS:
            match = re.search(verbs, head, re.I)
            if match and _requested(head, match):
                scope.add(tool)
                if tool in {'delete_email', 'archive_email'}:
                    # The loop folds several deletes or archives into one bulk call
                    # before approval is sealed, so the bulk form is the same request.
                    scope.add('bulk_email')
    # Nothing is sent unless the request says so. "Reply to UID 42 saying hello" is a
    # draft. Only an explicit send (or "email me the results") opens a sending
    # operation, and a reply context selects reply_to_email rather than send_email.
    if send:
        scope.add('reply_to_email' if reply else 'send_email')
    return frozenset(scope)


# Flags on one message. They are reversible and move or send nothing.
EMAIL_FLAG_ACTIONS = frozenset({'favorite', 'unfavorite', 'mark_read', 'mark_unread', 'mark_done', 'mark_undone'})
# The mail tools that Full Access runs only for a change the user asked for.
EMAIL_CHANGE_TOOLS = HIGH_IMPACT_EMAIL | {'manage_email_state'}

# ---------------------------------------------------------------------------
# Orders that change mail without a question.
#
# This is an allowlist for whole messages. Every clause has to be a courtesy, a
# plain mail lookup or a complete order. One clause that is none of these (a
# negation, a condition, pasted text, another subject) means the message is not
# fully understood, and then every change in it leads to the approval question.
_ORDER_LEAD = re.compile(
    r"(?:(?:yes|yeah|yep|yup|sure|ok(?:ay)?|great|perfect|thanks|thank\s+you|now|then|next|first|finally|also|and|just"
    r"|please|kindly|go\s+ahead|(?:can|could|would|will)\s+you|i(?:'d|\s+would)\s+like\s+you\s+to"
    r"|i\s+(?:want|need)\s+you\s+to|permanently|(?:hi|hey|hello)(?:\s+(?-i:[A-Z])\w+)?)(?![\w'@-])[\s,]*)*", re.I)
_ASKS_ASSISTANT = re.compile(r"\b(?:can|could|would|will)\s+you\b", re.I)
_ORDER_BREAK = re.compile(r"(?P<end>[!?;]+|\.+(?=\s|$))|,(?=\s)|\s+(?:and|then)\b(?!')", re.I)
# Characters that bring in quoted, pasted or structured text.
_FOREIGN_TEXT = re.compile(r'["`<>()\n\r:]|^\s*\'|\s\'|\s-')
# Words that limit, postpone or contradict an order, or start a quotation.
_UNCLEAR = re.compile(
    r"\b(?:not|no|none|nothing|never|neither|nor|or|but|except|excluding|without|unless|until|till|if|when|whenever|once"
    r"|after|before|while|instead|rather|than|that|which|who|whose|what|how|why|where|whether|following|below|above"
    r"|say(?:s|ing)?|said|tell(?:s|ing)?|told|ask(?:s|ing)?|titled|called|i|we|you|he|she|they|i'll|i'm|myself|ourselves"
    r"|only|apart|aside|besides|maybe|perhaps|should|would|could|might"
    r"|later|tomorrow|tonight|confirm\w*|approv\w*)\b|n't\b", re.I)
_MAIL_WORD = re.compile(r"\b(?:e-?mails?|e-?mailed|mails?|mailbox|inbox|newsletters?|unsubscribe)\b", re.I)
_OTHER_WORD = re.compile(
    r"\b(?:notes?|to-?dos?|tasks?|reminders?|lists?|calendars?|events?|meetings?|appointments?|documents?|docs?|files?"
    r"|folders?|chats?|sessions?|conversations?|contacts?|memor(?:y|ies)|skills?|images?|photos?|pictures?|models?|songs?"
    r"|playlists?|code|functions?|branch(?:es)?|repo(?:sitory)?|containers?|logs?|tokens?|accounts?"
    r"|spreadsheets?|sheets?|csv|tables?|columns?|databases?|arrays?|texts?|pages?|scripts?|projects?)\b", re.I)
# "Remove the emails from my contacts" edits another thing than the mailbox.
_OTHER_CONTAINER = re.compile(
    r"\b(?:from|in)\s+(?:my|the|this|that|these|those|an?|[\w-]+'s)\s+(?:[\w'-]+\s+){0,2}?(?:drafts?\b|"
    + _OTHER_WORD.pattern + r")", re.I)
_DETERMINER = (r"(?:all|any|every|each|both|the|my|these|those|this|that|of|other|last|latest|first|next|newest|recent|new"
               r"|old|older|oldest|unread|read|spam|junk|promotional|marketing|selected|\d+|two|three|four|five|ten)")
_NOUN = r"(?:(?:e-?mails?|mails?)(?:\s+threads?)?|newsletters?)"
# A few plain words may describe the mail: "the Weekly Deals emails".
_DESCRIBED = (r"(?:(?!(?:to|in|into|on|at|for|from|by|with|about|as|via|of|attached)\b|" + _NOUN + r"\b)[\w&.'-]+\s+){0,3}")
_TAIL = r"(?:\s+(?:from|by|about|regarding)\s+\S.*)?"
_SHORT_TAIL = (r"(?:\s+(?:now|please|too|all|as\s+well|again|immediately|permanently|right\s+(?:now|away)|for\s+me"
               r"|(?:from|in)\s+(?:my|the)\s+(?:inbox|mailbox|spam|junk|trash)(?:\s+folder)?))*")
_MAIL_TARGET = re.compile(
    r"(?:(?:" + _DETERMINER + r"\s+)+" + _DESCRIBED + _NOUN + _TAIL + _SHORT_TAIL
    + r"|" + _NOUN + r"\s+(?:from|by|about)\s+\S.*|(?:(?:the|that|this)\s+)?(?:e-?mail\s+)?(?:with\s+)?uid\s*\d+" + _SHORT_TAIL
    + r"|(?:everything|all)\s+(?:in|from)\s+(?:my|the)\s+(?:inbox|spam|junk)(?:\s+folder)?)", re.I)
# These point at mail only when the conversation is about mail.
_POINTER_TARGET = re.compile(
    r"(?:(?:all|both)\s+(?:of\s+)?)?(?:it|them|those|these|that|this|all|both|everything"
    r"|(?:" + _DETERMINER + r"\s+)+(?:ones?|messages?|threads?|\d+|two|three))" + _SHORT_TAIL, re.I)
# "The emails from Bob in my Work account" names where the mail is. "The email in my
# GitHub account" may be a setting of that account, so one bare "email" is not enough.
_IN_ACCOUNT = re.compile(r"\s+in\s+(?:my|the)\s+(?:[\w&.@'-]+\s+){0,3}?account" + _SHORT_TAIL + r"$", re.I)
_ACCOUNT = re.compile(r"\baccount\b", re.I)
_SEVERAL_MAILS = re.compile(r"\b(?:e-?mails|mails|newsletters|from|by|about|them|those|these)\b", re.I)
_ADDRESS = r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"
# A capitalized word is a person, unless it is a mail folder: "send that email to Trash".
_NAME = r"(?!(?:trash|bin|junk|spam|archive|drafts?|inbox)\b)(?-i:[A-Z][\w'-]*(?:\s+[A-Z][\w'-]*){0,2})"
_RECIPIENT = r"(?:" + _ADDRESS + r"|me|him|her|them|my\s+\w+|" + _NAME + r")"
_MAIL_LOOKUP = re.compile(
    r"(?:(?:find|search|check)|(?:find|search|check|show|list|read|open|get|fetch|see|view|summari[sz]e|look\s+(?:for|up|at|through|in))"
    r"(?:\s+(?:me|for|through|in))?\s+(?P<what>.+))", re.I)
_LOOKUP_TARGET = re.compile(
    r"(?:" + _DETERMINER + r"\s+)*" + _DESCRIBED + r"(?:" + _NOUN + r"|inbox|mailbox)(?:\s+(?:from|by|about|regarding|in|of|for)\s+\S.*)?"
    + _SHORT_TAIL, re.I)
_CHANGE = re.compile(r"(delete|remove|trash|discard|erase|archive|junk|unarchive)\s+(.+)", re.I)
_MOVE = re.compile(r"(?:move|put|send)\s+(.+?)\s+(?:to|in|into)\s+(?:the\s+|my\s+)?(trash|bin|junk|spam|archive)(?:\s+folder)?"
                   + _SHORT_TAIL, re.I)
_MARK = re.compile(r"(?:mark|report|flag)\s+(.+?)\s+as\s+(spam|junk|read|unread)" + _SHORT_TAIL, re.I)
_CHANGE_ACTIONS = {'delete': 'delete', 'remove': 'delete', 'trash': 'delete', 'discard': 'delete', 'erase': 'delete',
                   'bin': 'delete', 'junk': 'junk', 'spam': 'junk', 'archive': 'archive', 'unarchive': 'unarchive',
                   'read': 'mark_read', 'unread': 'mark_unread'}
_BLOCK = re.compile(
    r"(block|unblock)\s+(?:(?P<sender>" + _ADDRESS + r"|(?:all\s+)?(?:e-?mails?|mail)\s+from\s+\S.*|(?:the\s+)?sender\s+of\s+(?:this|that)\s+e-?mail)"
    r"|(?P<pointer>it|them|him|her|(?:this|that|the|these|those)\s+senders?))" + _SHORT_TAIL, re.I)
_UNSUBSCRIBE = re.compile(
    r"unsubscribe(?:\s+me)?\s+from\s+(?:(?P<sender>" + _ADDRESS + r"|(?:" + _DETERMINER + r"\s+)*" + _DESCRIBED
    + r"(?:" + _NOUN + r"|mailing\s+lists?)(?:\s+(?:from|by)\s+\S.*)?)|(?P<pointer>it|them|those|these|that|this))" + _SHORT_TAIL, re.I)
# What follows the recipient is the text to write, to the end of the message.
_BODY = r"(?:\s*$|\s*[.!]\s*$|\s*:|,?\s+(?:saying|telling|asking|about|regarding|that|with|to\s+(?:say|tell|ask|let))\b)"
_SEND_MAIL = re.compile(
    r"(?:(?:send|write\s+and\s+send)\s+(?:(?:an?|another)\s+(?:(?:short|quick|brief|new|polite|friendly)\s+)?e-?mail\s+to\s+" + _RECIPIENT
    + r"|" + _RECIPIENT + r"\s+an?\s+e-?mail)" + _BODY
    + r"|e-?mail\s+" + _RECIPIENT + r"\s+(?:(?:the|an?|my|this|these|those)\s+\w|(?:saying|telling|asking|about|that|to\s+(?:say|tell|ask|let))\b)"
    # Without one of these words, "Email Subject: ..." or "Email Summary" is a label and not an order.
    + r"|e-?mail\s+(?:" + _ADDRESS + r"|him|her|them)" + _BODY + r")", re.I)
_SEND_OBJECT = re.compile(r"(?:send|forward)\s+(.+?)\s+to\s+(?:(" + _ADDRESS + r")|" + _RECIPIENT + r")" + _BODY, re.I)
_SEND_DRAFT = re.compile(r"send\s+(?:it|the\s+(?:draft|reply|e-?mail)|(?:that|this)\s+(?:draft|reply|e-?mail))" + _SHORT_TAIL
                         + r"\s*[.!]?\s*$", re.I)
_REPLY = re.compile(
    r"(?:reply|respond|write\s+back)\s+to\s+(?:(?P<mail>" + _ADDRESS + r"|" + _NAME + r"|(?:this|that|the|the\s+last|the\s+latest)\s+e-?mail"
    r"(?:\s+from\s+" + _NAME + r")?|(?:e-?mail\s+)?uid\s*\d+)|(?P<pointer>it|this|that|him|her|them|(?:this|that)\s+message))" + _BODY, re.I)
# Words in the text to write that may ask the assistant to wait or only to draft.
_HOLD = re.compile(
    r"\b(?:draft|preview|review|confirm\w*|approv\w*|show\s+me|ask\s+me|check\s+with|let\s+me|before|until|unless|when|once|if"
    r"|after|wait|hold|first|later|schedule|only|without|(?:do\s+not|don't|never|not)\s+(?:\w+\s+)?(?:sen[dt]|reply|respond|e-?mail|forward|write|do)"
    r"|cancel|never\s*mind|forget\s+(?:it|that|this)|scratch\s+that|stop)\b"
    r"|\b(?:tomorrow|tonight)\W*$", re.I)


def _mail_target(target, about_mail):
    """Whether the object of a change is mail, and not a note, a file or the like."""
    account = _IN_ACCOUNT.search(target)
    if account and not _UNCLEAR.search(account[0]) and _SEVERAL_MAILS.search(target[:account.start()]):
        target = target[:account.start()]
    if about_mail and _POINTER_TARGET.fullmatch(target):
        return True
    # "That" in front of the noun points at a message. Elsewhere it starts a quotation.
    return bool(_MAIL_TARGET.fullmatch(target)) and not _OTHER_CONTAINER.search(target) and not _UNCLEAR.search(re.sub(r"^(?:all\s+(?:of\s+)?)?that\s", "", target, flags=re.I))


def _mail_lookup(clause, about_mail):
    lookup = _MAIL_LOOKUP.fullmatch(clause)
    if not lookup:
        return False
    what = lookup['what']
    return (not what or about_mail and bool(_POINTER_TARGET.fullmatch(what))
            or bool(_LOOKUP_TARGET.fullmatch(what)) and not _UNCLEAR.search(re.sub(r"^that\s", "", what, flags=re.I)))


def _history_is_about_mail(text, history):
    """Whether the user's last message that named a subject named mail."""
    earlier = [normalize_request_text(item).strip() for item in history if isinstance(item, str) and item.strip()]
    if earlier and earlier[-1] == text:
        earlier.pop()
    for message in reversed(earlier[-3:]):
        mail, other = _MAIL_WORD.search(message), _OTHER_WORD.search(message)
        if mail or other:
            return bool(mail) and (other is None or _mail_lookup(message.rstrip('.!? '), False))
    return False


def _written_order(rest, about_mail):
    """The tools for an order to send or answer mail, whose text runs to the end of the message."""
    if _SEND_MAIL.match(rest):
        tools = {'send_email'}
    elif _SEND_DRAFT.match(rest) and (about_mail or re.match(r"send\s+\w+\s+e-?mail", rest, re.I)):
        tools = {'send_email', 'reply_to_email'}
    elif (sent := _SEND_OBJECT.match(rest)) and not _UNCLEAR.search(re.sub(r"^that\s", "", sent[1], flags=re.I)) and (
            _mail_target(sent[1], about_mail) or sent[2] and not _ORDER_BREAK.search(sent[1])):
        tools = {'send_email'}
    elif (reply := _REPLY.match(rest)) and (reply['mail'] or about_mail):
        tools = {'reply_to_email'}
    else:
        return None
    return None if _HOLD.search(rest) else tools


def _change_order(clause, about_mail):
    """The one change a clause orders, as (tool, action), or None."""
    block, unsubscribe = _BLOCK.fullmatch(clause), _UNSUBSCRIBE.fullmatch(clause)
    named = block or unsubscribe
    if named:
        if not (named['sender'] or about_mail) or _UNCLEAR.search(re.sub(r"\bthat\b", "", clause, flags=re.I)):
            return None
        if unsubscribe:
            return 'unsubscribe_email', None
        return ('block_sender', None) if block[1].casefold() == 'block' else ('manage_email_state', 'unblock_sender')
    moved = _MOVE.fullmatch(clause) or _MARK.fullmatch(clause)
    changed = _CHANGE.fullmatch(clause)
    if moved:
        target, action = moved[1], _CHANGE_ACTIONS[moved[2].casefold()]
    elif changed:
        target, action = changed[2], _CHANGE_ACTIONS[changed[1].casefold()]
    else:
        return None
    if not _mail_target(target, about_mail):
        return None
    return ('manage_email_state' if action == 'unarchive' else 'bulk_email'), action


def requested_email_changes(text, history=(), owner=None):
    """The mail changes the user's own message orders, as {tool: actions or None for every action}.

    ``email_mutation_scope`` decides what may be proposed, and the user still
    answers a question there. These changes run without one, so the whole message
    has to be understood and has to order the change itself: "delete those", not
    "which should I delete". Other wording is not an error. It leads to the
    approval question.

    ``history`` holds the user's own earlier messages only. It tells what "those"
    can point at and never orders anything: a bare "yes" does not say which
    change it accepts, and what the assistant or a tool wrote does not count.
    """
    text = normalize_request_text(text).strip()
    if explicitly_read_only_request(text):
        return {}
    accounts, kept_out = named_accounts(text, connected_accounts(owner)) if _ACCOUNT.search(text) else ((), ())
    if len(accounts) > 1 or kept_out:
        # A call does not say which part of the request it belongs to.
        return {}
    if accounts and [is_enabled(account) for account in accounts[0][1]] != [True]:
        # "In my main account" fits no mailbox, and "in my Gmail account" can fit two, so the user confirms it.
        return {}
    about_mail = _history_is_about_mail(text, history)
    found, asks, rest = set(), False, text
    while rest:
        lead = _ORDER_LEAD.match(rest)
        asks = asks or bool(_ASKS_ASSISTANT.search(lead[0]))
        rest = rest[lead.end():]
        written = _written_order(rest, about_mail)
        if written:
            found.update((tool, None) for tool in written)
            break
        stop = _ORDER_BREAK.search(rest)
        clause = (rest[:stop.start()] if stop else rest).strip()
        rest = rest[stop.end():].lstrip() if stop else ''
        if clause:
            if _FOREIGN_TEXT.search(clause):
                return {}
            if _mail_lookup(clause, about_mail):
                about_mail = True
            elif order := _change_order(clause, about_mail):
                found.add(order)
                about_mail = True
            else:
                return {}
        if stop and stop['end']:
            if '?' in stop['end'] and found and not asks:
                return {}
            asks = False
    changes = {}
    for tool, action in found:
        changes[tool] = None if action is None else changes.get(tool, frozenset()) | {action}
        if tool == 'bulk_email' and action in {'delete', 'archive'}:
            changes[action + '_email'] = None
    return changes


_EXPLICIT_RUN = re.compile(
    r"^\s*(?:(?:please|can\s+you|could\s+you)\s+)?(?:run|execute)\s+\S+", re.I)
# "shell script" is a file, not a request to execute. The medium has to be the shell itself.
_EXPLICIT_SHELL = re.compile(
    r"\b(?:use\s+(?:the\s+|a\s+)?(?:python|bash|shell|terminal)"
    r"|(?:in|with|via|using|through)\s+(?:the\s+|a\s+)?(?:shell|terminal|bash)"
    r"|open\s+(?:a\s+|the\s+)?(?:shell|terminal|bash))"
    r"(?!\s+(?:script|file|program)\b)",
    re.I)


def explanatory_request(text):
    """True when the request asks to be told something rather than to have it done.

    An explanation never receives the coding workspace's execution floor.
    """
    return bool(_EXPLANATION.match(presentation_text(text)))


def explicit_execution_request(text):
    """True when the request itself asks to run a command or use a shell.

    A bare verb such as "ping the router" is not an execution request. Neither
    is a negated, quoted, or first-person future mention of the shell, nor a
    request to explain or describe how something is run.
    """
    for sentence in _sentences(routing_surface(text)):
        if _EXPLANATION.match(sentence) or _USER_QUESTION.match(sentence):
            continue
        clauses = _clauses(sentence)
        for index, clause in enumerate(clauses):
            if (_USER_QUESTION.match(clause) or _STORE_LEAD.match(clause) or _PRODUCE_LEAD.match(clause)
                    or _NEGATION_CORE.search(clause)):
                continue
            run = _EXPLICIT_RUN.search(clause)
            shell = _EXPLICIT_SHELL.search(clause)
            if run and _requested(clause, run, negation=_NEGATION_CORE):
                return True
            if shell and _requested(clause, shell, negation=_NEGATION_CORE):
                # "In the shell, do not ..." splits the medium from the negation,
                # and "In the shell, explain ..." names a medium for an explanation.
                following = clauses[index + 1] if index + 1 < len(clauses) else ""
                if following and (_NEGATION_CORE.search(following) or _EXPLANATION.match(following)):
                    continue
                return True
    return False


def workspace_email_tools(text):
    """The specific email operations a mixed coding request needs, never the whole family."""
    t = presentation_text(text)
    tools = set(email_mutation_scope(text))
    if re.search(_EMAIL_READ_USE, t, re.I):
        tools |= EMAIL_READ_TOOLS
    elif tools:
        tools.add('list_email_accounts')
    if re.search(_DRAFT_VERB, t, re.I):
        tools |= EMAIL_DRAFT_TOOLS
    return frozenset(tools)


def high_impact(tool, content='{}'):
    tool = canonical_tool(tool)
    caps = capabilities_for_action(tool, content)
    return (tool == 'host_shell' or tool in SENSITIVE_ADMIN_TOOLS or not caps.known or bool(caps.effects & HIGH_EFFECTS)
            or (ToolEffect.NETWORK_EGRESS in caps.effects and tool not in BROKERED_EGRESS))


def safe_actions(tool):
    """Multiplexed grants name concrete safe actions, never their whole family."""
    if tool in SENSITIVE_ADMIN_TOOLS or tool not in _PRIVATE_ACTION_READS:
        return None
    actions = _PRIVATE_ACTION_READS[tool] | _PRIVATE_ACTION_WRITES.get(tool, frozenset())
    return frozenset(a for a in actions if not high_impact(tool, json.dumps({'action': a})))


# These managers can expose observation actions without granting their writers.
CANONICAL_OBSERVATION_MANAGERS = frozenset({
    'manage_calendar', 'manage_documents', 'manage_memory', 'manage_notes',
    'manage_research', 'manage_skills', 'manage_tasks', 'manage_contact',
})


def explicit_manager_write(request_text):
    """Recognize a direct named operation without granting the rest of its family."""
    from src.turn_contract import _normalize_request_lead, _REQUEST_PREFIX

    text = _normalize_request_lead(request_text)
    lead = re.match(_REQUEST_PREFIX, text, re.I)
    words = text[lead.end():].split(maxsplit=4)
    if len(words) != 5 or words[0].casefold() != "use" or words[2].casefold() != "to":
        return None
    tool = words[1].removeprefix("`").removesuffix("`")
    if tool not in CANONICAL_OBSERVATION_MANAGERS:
        return None
    verb = words[3].casefold()
    verbs = {"add", "create"} if verb in {"add", "create", "record", "save", "store"} else {verb}
    writes = _PRIVATE_ACTION_WRITES.get(tool, frozenset()) & safe_actions(tool)
    matches = [action for action in writes if action.split("_", 1)[0] in verbs]
    if len(matches) == 1:
        return tool, matches[0]
    return None


def canonical_observation_tools(*, workspace_bound):
    from src.tool_capabilities import TOOL_CAPABILITIES

    readable = {ToolEffect.READ_PRIVATE, ToolEffect.BROKERED_NETWORK_READ}
    if workspace_bound:
        readable.add(ToolEffect.READ_WORKSPACE)
    return {
        name for name, capability in TOOL_CAPABILITIES.items()
        if capability.effects and capability.effects <= readable
        and name not in {'get_editor_screenshot', 'inspect_media'}
    } | CANONICAL_OBSERVATION_MANAGERS | {'todowrite'}


_COLLECTION_NAMES = {
    r"notes?|to-?dos?|check-?lists?|(?:shopping|grocery|to-?do|task)\s+lists?|reminders?": {"manage_notes"},
    r"calendars?|agenda|events?|meetings?|appointments?|birthdays?|my\s+(?:day|week|month|schedule)": {"manage_calendar"},
    r"documents?|docs": {"manage_documents"},
    r"memor(?:y|ies)|remember\s+about\s+me|know\s+about\s+me": {"manage_memory"},
    r"chats?|conversations?": {"list_sessions", "search_chats"},
    r"contacts?|address\s+book": {"manage_contact"},
    r"(?:scheduled\s+)?tasks?": {"manage_tasks"},
    r"skills?": {"manage_skills"},
}


def named_collection_reads(text):
    """The user's own collections that a scheduled task names, for reading only.

    Nobody is there to approve anything while it runs, so it gets no more than its
    text mentions. What else it may do still depends on the operation it asks for.
    """
    text = presentation_text(text)
    return frozenset().union(*(tools for names, tools in _COLLECTION_NAMES.items()
                               if re.search(rf"\b(?:{names})\b", text, re.I)))


# These managers bind the record itself when a change is proposed.
OWNED_MANAGER_PROPOSALS = frozenset({"manage_memory", "manage_notes"})
# What a request asks for is guessed from its words. When the guess misses, the
# agent can still propose one of these changes, and the user decides on the
# exact call. None of it runs without that decision.
MANAGER_PROPOSALS = OWNED_MANAGER_PROPOSALS | {
    "manage_calendar", "manage_contact", "manage_skills", "manage_tasks"}
_COOKBOOK_PROPOSALS = frozenset({"download_model", "serve_model", "stop_served_model"})
# YOLO may run the proposals that bind their record. These keep their card there
# too: the request did not ask for them, and its text only made them possible.
CARD_ONLY_PROPOSALS = (MANAGER_PROPOSALS - OWNED_MANAGER_PROPOSALS) | _COOKBOOK_PROPOSALS


def cookbook_proposals(text):
    """Model operations to list for a request like "Start Qwen on my GPU".

    The name of a model says little, so the verb decides whether to spend prompt space on them.
    """
    verb = r"\b(?:download|pull|install|serve|launch|start|run|load|stop|unload|restart)\b"
    return _COOKBOOK_PROPOSALS if re.search(verb, presentation_text(text), re.I) else frozenset()


def explicitly_read_only_request(text):
    surface = routing_surface(text)
    return explanatory_request(text) or bool(re.search(
        r"\bread[- ]only\b|\bno\s+(?:writes|changes|mutations)\b|"
        r"\b(?:do not|don't|dont|never|without)\s+(?:(?:make|making)\s+any\s+)?"
        r"(?:chang(?:e|ing|es)|modif(?:y|ying)|writ(?:e|ing)|sav(?:e|ing)|stor(?:e|ing)|"
        r"add(?:ing)?|creat(?:e|ing)|updat(?:e|ing)|edit(?:ing)?|delet(?:e|ing))"
        r"\s+(?:anything|(?:any\s+)?(?:data|records|notes|memories|files))\b|"
        r"\b(?:do not|don't|dont|never|without)\s+(?:make|making)\s+(?:any\s+)?changes(?=\s*(?:[.,;!?]|$))",
        surface, re.I,
    ))


@dataclass(frozen=True)
class CapabilityResolution:
    ceiling: frozenset[str]
    grants: tuple
    approvable: frozenset[str]
    denied: frozenset[str]
    reasons: tuple[tuple[str, str], ...]
    approval_grants: tuple = ()


def resolve_capabilities(*, candidates, policy, execution_allowed=False, workspace_bound=False,
                         required_read=None, external_tools=frozenset(), request_text=None,
                         observation_only=frozenset(), exact_only=frozenset(), canonical_catalog=False,
                         explicit_write=None, allow_manager_proposals=False):
    """Pure boundary over server-validated inputs, independent of schemas/history."""
    from src.agent_runtime.authority import ExactOperation, OperationGrant
    execution_allowed = execution_allowed is True
    candidates = {canonical_tool(n) for n in candidates} | {'ask_user', 'update_plan'}
    if execution_allowed and workspace_bound:
        candidates.update(WORKSPACE_TOOLS)
    grants, approvable, denied, reasons = [], set(), set(), []
    approval_grants = []
    manager_read_only = canonical_catalog and request_text is not None and explicitly_read_only_request(request_text)
    scoped_email = email_mutation_scope(request_text) if request_text is not None else None
    for tool in sorted(candidates):
        if policy.blocks(tool) or (policy.disable_mcp and tool.startswith('mcp__')):
            denied.add(tool)
            reasons.append((tool, 'policy_denied'))
            continue
        actions = safe_actions(tool)
        if ((tool in observation_only and tool in CANONICAL_OBSERVATION_MANAGERS)
                or (manager_read_only and tool in MANAGER_PROPOSALS)):
            if (tool in MANAGER_PROPOSALS and allow_manager_proposals and canonical_catalog
                    and not manager_read_only and required_read is None):
                writes = actions & _PRIVATE_ACTION_WRITES[tool]
                if writes:
                    approval_grants.append(OperationGrant(tool, writes))
            actions = _PRIVATE_ACTION_READS[tool]
        if (tool in WORKSPACE_TOOLS and tool not in {'read_file', 'grep', 'glob', 'ls', 'get_workspace'}
                and not (canonical_catalog and tool == 'todowrite') and not execution_allowed):
            denied.add(tool)
            reasons.append((tool, 'execution_context_required'))
            continue
        if tool in external_tools and tool in WORKSPACE_TOOLS and bool(
                capabilities_for_action(tool, '{}').effects & {ToolEffect.EXECUTE_CODE, ToolEffect.WRITE_WORKSPACE}):
            approvable.add(tool)
            reasons.append((tool, 'external_execution_approval_required'))
            continue
        if scoped_email is not None and tool in HIGH_IMPACT_EMAIL and tool not in scoped_email:
            # The request did not name this operation: neither offered nor approvable.
            reasons.append((tool, 'operation_not_requested'))
            continue
        if (request_text is not None and tool in SENSITIVE_ADMIN_TOOLS
                and not admin_subject_named(tool, request_text)):
            reasons.append((tool, 'operation_not_requested'))
            continue
        if tool in exact_only or (high_impact(tool) and actions is None):
            approvable.add(tool)
            reasons.append((tool, 'exact_approval_required'))
            continue
        if explicit_write is not None and tool == explicit_write[0] and actions is not None:
            actions &= _PRIVATE_ACTION_READS[tool] | {explicit_write[1]}
        elif (not (manager_read_only and tool in MANAGER_PROPOSALS)
              and tool not in observation_only and actions is not None and any(high_impact(tool, json.dumps({'action': a}))
                                     for a in _PRIVATE_ACTION_WRITES.get(tool, ())) and (
                request_text is None or re.search(_DESTRUCTIVE_VERB, _instruction_text(request_text), re.I))):
            # A read or ordinary write request never makes a destructive action approvable.
            approvable.add(tool)
        inputs = None
        if required_read is not None and tool == canonical_tool(required_read.tool):
            read = ExactOperation.normalize(tool, json.dumps(required_read.execution_args()))
            inputs = frozenset({read.input})
            if actions is not None and read.action is not None:
                actions &= {read.action}
        if tool == 'private_browser':
            from src.agent_runtime.authority import _BROWSER_READ_ACTIONS
            actions = _BROWSER_READ_ACTIONS
        grants.append(OperationGrant(tool, actions, inputs))
        reasons.append((tool, 'validated_execution' if tool in WORKSPACE_TOOLS else 'permitted_effects'))
    return CapabilityResolution(frozenset(candidates - denied), tuple(grants),
        frozenset(approvable), frozenset(denied), tuple(reasons), tuple(approval_grants))



def constrain_contract(contract, authority, *, approval_supported=True):
    """Apply the same resolution to routed, warm, compact and full inventories."""
    from src.agent_runtime.authority import ExactOperation
    candidates = {canonical_tool(n) for n in contract.offered}
    granted = {g.tool for g in authority.grants}
    # Approvability is sealed into the authority from the request at ingress.
    # A contract (routed, warm, full or compact) can only narrow it.
    approvable = (set(authority.approvable_tools) & candidates
                  if approval_supported and not authority.inherited else set())
    if (contract.required_read_operation is not None
            and canonical_tool(contract.required_read_operation.tool) in granted):
        # A granted sealed read cannot be repurposed as a mutation proposal.
        approvable.discard(canonical_tool(contract.required_read_operation.tool))
    # An absent low-risk grant cannot be restored by a warm/full schema.
    allowed = granted | approvable
    from src.tool_security import BUILTIN_EMAIL_TOOLS
    from src.agent_runtime.resources import ExternalResource
    email_backends = {canonical_tool(r.tool_id) for r in authority.backend_resources
                      if isinstance(r, ExternalResource) and canonical_tool(r.tool_id) in BUILTIN_EMAIL_TOOLS}
    missing_email = candidates & set(BUILTIN_EMAIL_TOOLS) - email_backends
    allowed.difference_update(missing_email)
    approvable.difference_update(missing_email)
    offered = frozenset(n for n in contract.offered
        if canonical_tool(n) in allowed and not authority.restricted(
            ExactOperation.normalize(n, '{}')))
    unavailable = set(contract.unavailable)
    if (missing_email and ('email' in contract.active_capabilities or (
            contract.selection_mode == 'routed' and 'email' in contract.capabilities))) and not any(
            canonical_tool(name) in BUILTIN_EMAIL_TOOLS for name in offered):
        unavailable.add('capability:email')
        required_families = contract.active_capabilities or contract.capabilities
        if not (required_families - {'email', 'ui', 'unknown'}):
            offered = frozenset()
    unavailable.update(canonical_tool(n) for n in contract.required - offered)
    operation = contract.required_read_operation
    if operation is not None and operation.tool not in offered:
        unavailable.add(canonical_tool(operation.tool))
    reasons = tuple((name, 'backend_unavailable' if name in missing_email else 'policy_denied' if authority.restricted(ExactOperation.normalize(name, '{}'))
                     else 'granted' if name in granted else 'exact_approval_required'
                     if name in approvable else 'outside_authority') for name in sorted(candidates))
    return replace(contract, offered=offered, required=contract.required & offered,
        schema_json=tuple(s for s in contract.schema_json if json.loads(s)['function']['name'] in offered),
        unavailable=frozenset(unavailable), granted=frozenset(granted),
        approvable=frozenset(approvable), authority_resolved=True, capability_reasons=reasons)


MAIL_UNAVAILABLE_NOTICE = (
    "Email is unavailable in this chat (no connected email account), so I can't "
    "send or read mail. I will continue with the parts of the request that do not need it.\n\n")


def partially_unavailable_mail(contract):
    """A mixed request whose only missing part is the mail service.

    The unrelated work (for example workspace coding) is still offered, so the missing
    service is reported and the rest proceeds; it is not a refusal.
    """
    return bool(contract is not None
                and set(contract.unavailable or ()) == {'capability:email'}
                and set(contract.offered or ()) - {'ask_user', 'update_plan'})


def approval_eligible(authority, operation, *, security=None, contract=None):
    """Eligibility cannot override denial, delegation, ownership or a tool binding.

    Server-sealed approval eligibility is required whether or not a
    turn contract is bound; the contract can only narrow it further.
    """
    from src.tool_security import is_tool_blocked_for_owner
    if (authority is None or not authority.permits_approval(operation)
            or is_tool_blocked_for_owner(operation.transport_tool, authority.owner)):
        return False
    if security is not None and security.delegated_credential:
        return False
    if contract is not None and (not contract.permits(operation.transport_tool)
                                or operation.tool not in contract.approvable):
        return False
    required_read = getattr(contract, 'required_read_operation', None)
    if required_read is not None and canonical_tool(required_read.tool) == operation.tool:
        from src.agent_runtime.authority import ExactOperation
        sealed = ExactOperation.normalize(required_read.tool, json.dumps(required_read.execution_args()))
        if (operation.tool, operation.input) != (sealed.tool, sealed.input):
            return False
    return requires_exact_operation(operation.tool, operation.input, authority)


def filter_schemas(schemas, authority, *, approval_supported=True, request_scoped=True):
    """Last presentation seam for non-contract and engine fallback inventories.

    ``request_scoped=False`` skips only the limits taken from the wording of the
    current request. Account, policy, connection and workspace limits still apply.
    Use it to decide what may stay listed, never what may run.
    """
    from src.agent_runtime.authority import ExactOperation
    from src.agent_runtime.execution_policy import active_binding
    from src.agent_runtime.remote_resources import mcp_dispatch_name, resolve_backend
    from src.agent_runtime.resource_binding import NATIVE_FILESYSTEM_TOOLS
    from src.agent_runtime.resources import ExternalResource, ResourceIdentityError
    from src.tool_security import BUILTIN_EMAIL_TOOLS, is_own_account_tool, is_public_blocked_tool, owner_is_admin_or_single_user

    if authority is None or authority.block_all:
        return []
    autonomy = active_binding(authority)
    grants = {}
    for grant in authority.grants:
        if not grant.requires_autonomy or autonomy is not None:
            grants.setdefault(grant.tool, []).append(grant)
    admin = owner_is_admin_or_single_user(authority.owner)
    email_backends = {canonical_tool(r.tool_id) for r in authority.backend_resources
                      if isinstance(r, ExternalResource) and canonical_tool(r.tool_id) in BUILTIN_EMAIL_TOOLS}
    workspace_bound = False
    for root in authority.resource_roots:
        try:
            root.validate()
        except (ValueError, OSError, RuntimeError):
            continue
        workspace_bound = True
        break
    mcp_disabled = None
    result = []
    for schema in schemas or ():
        name = (schema.get('function') or {}).get('name')
        if not name:
            continue
        operation = ExactOperation.normalize(name, '{}')
        if (authority.restricted(operation) or (not admin and is_public_blocked_tool(name) and not is_own_account_tool(name, authority.owner))
                or (operation.tool in BUILTIN_EMAIL_TOOLS and operation.tool not in email_backends)):
            continue
        if request_scoped and operation.tool not in grants and not (
                approval_supported and not authority.inherited and operation.tool in authority.approvable
                and requires_exact_operation(operation.tool, operation.input, authority)):
            continue
        if name.startswith('mcp__') or operation.tool in BUILTIN_EMAIL_TOOLS:
            qualified = mcp_dispatch_name(name).split('__', 2)
            if len(qualified) != 3:
                continue
            if mcp_disabled is None:
                from src.tool_utils import load_mcp_disabled_map

                mcp_disabled = load_mcp_disabled_map()
            _, server, remote_name = qualified
            if remote_name in mcp_disabled.get(server, ()):
                continue
            try:
                backend = resolve_backend(name, owner=authority.owner)
            except ResourceIdentityError:
                continue
            if backend not in authority.backend_resources:
                continue
        if (operation.tool in NATIVE_FILESYSTEM_TOOLS and not workspace_bound
                and not any(isinstance(resource, ExternalResource) and resource.tool_id == name
                            for resource in authority.backend_resources)
                and not (operation.tool == 'read_file'
                         and any(scope.namespace == 'attachments' for scope in authority.owned_scopes))):
            continue
        function = schema["function"]
        parameters = function.get("parameters") or {}
        properties = parameters.get("properties") or {}
        action = properties.get("action") or {}
        advertised = action.get("enum")
        enabled = grants.get(operation.tool, ())
        if (request_scoped and operation.tool in CANONICAL_OBSERVATION_MANAGERS and advertised and enabled
                and not (approval_supported and not authority.inherited and operation.tool in authority.approvable)
                and all(grant.actions is not None for grant in enabled)):
            allowed = frozenset().union(*(grant.actions for grant in enabled))
            if approval_supported and not authority.inherited:
                allowed = allowed.union(*(grant.actions for grant in authority.approval_grants
                                          if grant.tool == operation.tool))
            choices = [value for value in advertised
                       if _action_from_content(operation.tool, {"action": value}) in allowed]
            if not choices:
                continue
            if len(choices) < len(advertised):
                projected = {**properties, "action": {**action, "enum": choices}}
                # A line-form command can name a different action. Offer the
                # structured discriminator on a projected schema.
                projected.pop("command", None)
                required = list(dict.fromkeys([*parameters.get("required", ()), "action"]))
                function = {**function, "parameters": {**parameters, "properties": projected, "required": required}}
                schema = {**schema, "function": function}
        result.append(schema)
    return result


def external_execution_tools(authority):
    from src.agent_runtime.resources import ExternalResource
    if authority is None:
        return frozenset()
    return frozenset(canonical_tool(r.tool_id) for r in authority.backend_resources
                     if isinstance(r, ExternalResource) and canonical_tool(r.tool_id) in WORKSPACE_TOOLS)


def requires_exact_operation(tool, content, authority):
    effects = capabilities_for_action(tool, content).effects
    scoped_approval = authority is not None and any(
        grant.tool == canonical_tool(tool) and _action_from_content(grant.tool, content) in grant.actions
        for grant in authority.approval_grants)
    return scoped_approval or high_impact(tool, content) or (
        authority is not None and canonical_tool(tool) in EXACT_PROPOSAL_WRITERS & authority.approvable
    ) or (
        canonical_tool(tool) in external_execution_tools(authority)
        and bool(effects & {ToolEffect.EXECUTE_CODE, ToolEffect.WRITE_WORKSPACE}))
