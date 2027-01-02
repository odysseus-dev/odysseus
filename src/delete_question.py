"""Tell a question about deleting from a request to delete.

"What would happen if I deleted my backup task?" wants an answer. Small models sometimes do it instead, and a
deleted record does not come back. Only a message that clearly asks about deleting, and orders nothing, is a
question here. Everything else passes, so a request never needs a second question.
"""
import re

from backend.agent.capabilities import routing_surface

DELETE_ONLY_ASKED_ABOUT = (
    'Nothing was deleted. The user asked a question about deleting and did not ask to delete anything. '
    'Answer the question now, and do not call delete again in this turn.'
)

_DELETE = (r"(?:delet(?:e[ds]?|ing)|remov(?:e[ds]?|ing)|eras(?:e[ds]?|ing)|cancel(?:s|l?ed|l?ing)?|trash(?:ed|ing)?"
           r"|discard(?:ed|ing)?|g[eo]t(?:ting)?\s+rid\s+of"
           r"|(?:l['ae]s?\s*)?(?:supprim|effac|enl[eè]v|retir|annul)\w*)\b")
_DELETING = r"(?:delet|remov|eras|cancell?|trash|discard|gett)ing\b"
_GAP = r"\s+(?:[\w'-]+\s+){0,3}?"
# "what happens if I delete it", "et si je supprimais la tâche ?". Counts only in a sentence that asks something.
_ASKS = re.compile(r"\?|\b(?:what|how|will|would|que|quoi|comment|est-ce|ce\s+qui)\b|\bqu'", re.I)
# "when you have deleted it" and "when you get time" set the moment for an order, so they ask nothing.
_IF_DELETED = re.compile(
    rf"\b(?:if|in\s+case|when(?:ever)?|once|before|after)\s+"
    rf"(?:i|we|one|someone|somebody|you(?!\s+(?:have|can|could|get(?!\s+rid))\b)){_GAP}{_DELETE}"
    rf"|\b(?:when|before|after)\s+{_DELETING}"
    rf"|\b(?:si|quand|lorsqu(?:e\s+|'))\s*(?:je\s+|j'|on\s+|nous\s+|quelqu'un\s+"
    rf"|(?:tu|vous)\s+(?!(?:as|avez|peux|pouvez|pourrais|pourriez)\b))(?:[\w'-]+\s+){{0,3}}?{_DELETE}"
    rf"|\b(?:if|when|once)\s+(?:[\w'-]+\s+){{1,6}}?(?:is|are|was|were|gets?|got)\s+{_DELETE}"
    rf"|\b(?:si|quand)\s+(?:[\w'-]+\s+){{1,6}}?(?:est|sont|était|étaient)\s+{_DELETE}"
    rf"|\b(?:consequences?|effects?|impact|risks?)\s+of\s+{_DELETING}"
    r"|\b(?:conséquences?|effets?|impact|risques?)\s+(?:de|d'une)\s+(?:la\s+)?suppression\b", re.I)
_ASKING = re.compile(
    # "how do I delete it", "comment est-ce qu'on supprime une tâche"
    rf"\bhow\s+(?:(?:do|can|could|would|should)\s+(?:i|we|you|one)|i|to){_GAP}{_DELETE}"
    rf"|\bcomment\s+(?:(?:est-ce\s+)?(?:qu'on|que\s+je|je|on|faire\s+pour|puis-je|peut-on|dois-je)\s+)?"
    rf"(?:(?:peux|peut|dois|doit|pourrais|fais\s+pour|fait\s+pour)\s+)?{_DELETE}"
    # "should I delete it", "est-ce que je peux supprimer la tâche"
    rf"|\b(?:should|must|may|can|could|would|do|did)\s+i\b(?!\s+(?:have|get|ask)\b)(?:{_GAP}|\s.{{0,200}}?\bor\s+){_DELETE}"
    rf"|\bshould\s+we{_GAP}{_DELETE}"
    rf"|(?:\best-ce\s+que\s+je\s+(?:peux|dois|devrais|pourrais)|\b(?:puis|dois|devrais|pourrais)-je|\bfaut-il)"
    rf"\s+(?:(?!demander)[\w'-]+\s+){{0,3}}?{_DELETE}"
    rf"|\bje\s+(?:peux|dois|devrais)\s+(?:(?!demander)[\w'-]+\s+){{0,3}}?{_DELETE}.*\?"
    # "is it safe to delete it", "will deleting it stop the backups"
    rf"|\b(?:is\s+it|is\s+there\s+a\s+way){_GAP}to\s+{_DELETE}"
    rf"|\b(?:est-ce|c'est|est-il){_GAP}(?:de|d')\s*{_DELETE}.*\?"
    rf"|\b(?:does|will|would|is|can|could)\s+{_DELETING}"
    # "ask me before you delete it", "demande-moi si tu dois la supprimer"
    rf"|(?<!n't\s)(?<!not\s)(?<!never\s)\bask\s+me\s+(?:first\s+)?(?:if|whether|before)\b[^,]{{0,80}}?{_DELETE}"
    rf"|\bdemandez?-moi\s+(?:d'abord\s+)?(?:si|avant)\b[^,]{{0,80}}?{_DELETE}", re.I)

_START = (r"^\W*(?:(?:please|ok(?:ay)?|yes|yeah|no|then|now|so|just|also|and|but|actually|anyway|if\s+(?:so|not|yes)"
          r"|oui|non|alors|donc|puis|et|mais|sinon|d'accord|stp|svp|s'il\s+(?:te|vous)\s+pla[iî]t)\b\W*)*")
# "Can you tell me how to delete it" orders an answer, not a deletion.
_TO_DO = r"\b(?:(?!\b(?:how|what|if|whether|before\s+i|comment|si|avant\s+que\s+je)\b).)*?"
_ORDER = re.compile(
    _START + r"(?:(?:go\s+ahead\s+and\s+)?(?:delete|remove|erase|cancel|trash|discard|get\s+rid\s+of|drop)\b"
    r"|(?:supprime|efface|enl[eè]ve|retire|annule)[zr]?\b"
    r"|(?:do\s+(?:it|so|that)|go\s+ahead|please\s+do|fais-le|faites-le|vas-y|allez-y)\b"
    rf"|(?:(?:can|could|would|will)\s+you|you\s+(?:can|should|may|must)|let's|i(?:'d|\s+would)\s+like|i\s+(?:want|need)){_TO_DO}{_DELETE}"
    rf"|(?:(?:est-ce\s+que\s+)?tu\s+(?:peux|pourrais)|peux-tu|pourrais-tu|pouvez-vous|pourriez-vous|vous\s+pouvez"
    rf"|je\s+(?:veux|voudrais)|j'aimerais|il\s+faut){_TO_DO}{_DELETE})", re.I)
# "I don't know how to delete it, can you do it?", "it would be nice if you deleted it", "et si tu la supprimais ?"
_ASKS_AJAX = re.compile(
    r"(?<!how\s)(?<!what\s)\b(?:can|could|will)\s+you\s+(?:(?:please|just|maybe)\s+)?(?:do|handle)\s+(?:it|that|this)\b"
    r"|(?<!comment\s)\b(?:tu\s+(?:peux|pourrais)|peux-tu|pourrais-tu|vous\s+pouvez|pouvez-vous|pourriez-vous)\s+"
    r"(?:(?:me|juste)\s+)?(?:le\s+faire|faire\s+(?:ça|cela)|(?:t'en|vous\s+en)\s+(?:charger|occuper))\b"
    r"|\b(?:great|nice|good|ok(?:ay)?|helpful|grateful|glad|appreciate(?:\s+it)?)\s+if\s+you\b"
    rf"|^\W*et\s+si\s+(?:tu|vous)\s+(?:[\w'-]+\s+){{0,3}}?{_DELETE}[^,?]*\?\s*$", re.I)
# "Do you want me to delete it?" from Ajax. The yes counts only when the question about deleting follows directly:
# "Yes, and what happens…", "Yes. What happens…". "Yes? What…", "Yes, what…" and "Yes. Hold on, what…" are not a yes yet.
_OFFERS = re.compile(r"\b(?:delete|remove|erase|cancel|trash|discard|get\s+rid\s+of|supprim(?:e|er)|effacer?|enl[eè]ver?|retirer?)\b.*\?", re.I)
_YES = re.compile(
    r"\W*(?:yes|yeah|yep|oui|ouais)(?:,?\s+(?:please|thanks|thank\s+you|merci|stp|svp|s'il\s+(?:te|vous)\s+pla[iî]t))?"
    r"(?:\s*(?:!+|[\n;]|\.(?!\.))\s*(?:(?:and|et)\s+)?|\s*,?\s*(?:and|et)\s+)(?:(?:also|aussi)\b,?\s*)?"
    r"(?=(?:what|how|will|would|do|does|is|are|if|when|tell\s+me|que|quoi|quel(?:le)?s?|comment|est-ce|ce\s+qui|si|quand|dis-moi|dites-moi)\b"
    r"|qu')", re.I)
# Said anywhere, these take the yes back: "Yes, and what happens if I delete it? Don't do it yet."
_HOLDS_BACK = re.compile(
    r"\b(?:hold\s+on|hang\s+on|wait|not\s+yet|before|first(?=\s*(?:[,.;!?]|$))|actually|(?<!if\si\s)(?:don't|do\s+not)"
    r"|attends|attendez|pas\s+(?:encore|tout\s+de\s+suite|maintenant)|avant|d'abord|en\s+fait|ne\s+(?:la|le|les)\s+\w+\s+pas)\b", re.I)
_SENTENCE = re.compile(r"[^.;!?\n]+[.;!?]*")
# "How do I find and delete it" is one question, so a bare "and" starts a new clause only after the deletion.
_CLAUSE = re.compile(r"(,\s*(?:(?:and|then|et|puis)\s+)?|\s+(?:then|but|so|puis|mais|donc|alors)\s+|\s+(?:and|et)\s+)", re.I)


def _orders(sentence):
    if _ASKS_AJAX.search(sentence):
        return True
    pieces = _CLAUSE.split(sentence)
    for index in range(0, len(pieces), 2):
        joined = pieces[index - 1].strip().lower() if index else ""
        if joined in {"and", "et"} and not re.search(_DELETE, pieces[index - 2], re.I):
            continue
        if _ORDER.match(pieces[index]):
            return True
    return False


def _asks(sentence):
    return bool(_ASKING.search(sentence) or _ASKS.search(sentence) and _IF_DELETED.search(sentence))


def _offers_to_delete(reply):
    return any(_OFFERS.search(sentence) and not _IF_DELETED.search(sentence) and not re.search(r"\bhow\b|\bcomment\b", sentence, re.I)
               for sentence in _SENTENCE.findall(routing_surface(reply)))


def _says_yes(surface):
    yes = _YES.match(surface)
    return bool(yes and _asks(_SENTENCE.match(surface, yes.end()).group()) and not _HOLDS_BACK.search(surface))


def only_asks_about_deleting(text, previous_reply=""):
    """True when the message asks about deleting something and asks for no deletion."""
    surface = routing_surface(text)
    sentences = _SENTENCE.findall(surface)
    return (any(map(_asks, sentences)) and not any(map(_orders, sentences))
            and not (_says_yes(surface) and _offers_to_delete(previous_reply)))


def reply_before(history, text):
    """What Ajax last said before the user's message *text*."""
    found = False
    for message in reversed(history):
        if (message.get("metadata") or {}).get("trusted") is False:
            continue  # the clock and other context that the app adds next to the message
        role, content = message.get("role"), message.get("content")
        if not found:
            found = role == "user" and content == text
        elif role == "user":
            return ""
        elif role == "assistant" and str(content or "").strip():
            return str(content)
    return ""


def delete_question_error(name, args, *, user_text="", previous_reply=""):
    """What to tell the model when it deletes a record that the user only asked about."""
    action = str(args.get("action") or "").strip().lower()
    deletes = (
        name in {"manage_tasks", "manage_notes", "manage_calendar", "manage_documents"}
        and action in {"delete", "delete_event"}
        or name == "app_api" and str(args.get("method") or "").strip().upper() == "DELETE"
    )
    return DELETE_ONLY_ASKED_ABOUT if deletes and only_asks_about_deleting(user_text, previous_reply) else ""
