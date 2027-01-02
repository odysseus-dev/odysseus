"""Compare short statements about the user, and check that the user really made them.

The rules are deliberately simple. They back up a model that may be small and
they decide what must not happen: a changed fact is never a duplicate, and
something the user did not say is never saved. Words are Unicode, so the rules
hold in every language; the word lists only sharpen them for common ones.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Iterable, Mapping

# Letters and digits, with the marks that belong inside e-mail addresses,
# versions and names such as C++.
_WORD = re.compile(r"[^\W_]+(?:[@.+'’_-]+[^\W_]+)*\+*")

# Function words carry no distinguishing content.
_STOPWORDS = frozenset(
    "a an the and or but if then of to in on at for with by from as is are was "
    "were be been being do does did has have had it its this that these those "
    "there here user users user's someone somebody they them their he she her him "
    "his i we you your my our me us who whom whose what when where why how also too "
    "currently now still about into over under again more most very can could "
    "may might must will would should "
    "o os um uma e ou de da do das dos em no na nos nas que com para por ao se eu "
    "el la los las un una y en con su sus lo le les des du et est une dans pour au aux "
    "der die das und ein eine ist im am zu den dem mit von auf il di che per".split()
)

# Scripts written without spaces between words.
_UNSPACED = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\u0e00-\u0e7f]")

_NEGATION = frozenset(
    "not no never don't doesn't didn't isn't aren't wasn't "
    "hasn't haven't can't cannot won't longer without stopped quit "
    "não nunca já jamais ya nunca pas plus jamais nicht kein keine nie mehr non più".split()
)
# "No" negates in English, Spanish and Italian. In Portuguese it means "in the",
# and these words show that a statement is Portuguese. "São", "num" and "numa" are
# left out because names start with them ("São Paulo", "Num Lock"), and "está"
# because it is Spanish too.
_PORTUGUESE = frozenset(
    "um uma uns umas em na nas com ao aos não é tem têm tenho sou estou estão gosto gosta prefiro também "
    "seu sua seus suas meu minha meus minhas "
    "utilizador utilizadora usuário usuária "
    "moro mora trabalho trabalha estudo estuda nasci nasceu".split()
)
# "O" is also "or" in Spanish and Italian, and "os" is part of "Mac OS". They count
# only before the "no": "O João vive no Porto", but "No come carne o pescado".
_PORTUGUESE_BEFORE_NO = frozenset(("o", "os"))
_OTHER_NO_LANG = frozenset(
    "the has have had is are was were an and in on at of to for with from "
    "el la los las un una y en con su sus tiene tienen "
    "il lo gli del della".split()
)

_CHANGE = re.compile(
    r"\b(?:now|moved|changed|switched|no longer|not any ?more|any ?more|instead|replaced|upgraded|quit|"
    r"stopped|used to|agora|mudei|mud[aá]mos|já não|deixei|troquei|ahora|cambi[ée]|ya no|dej[ée]|"
    r"maintenant|désormais|déménagé|changé|jetzt|nicht mehr|umgezogen|gewechselt|adesso|ora|cambiato)\b", re.I)
_ENDED = re.compile(
    r"\b(?:no longer|not any ?more|any ?more|stopped|quit|gave up|já não|deixou|ya no|dejó|n['’e] ?\w+ plus|"
    r"nicht mehr|aufgehört|non più)\b", re.I)
_ADDITION = re.compile(
    r"\b(?:also|too|as well|another|both|também|outr[oa]|también|otr[oa]|aussi|autre|auch|noch ein\w*|anche|altr[oa])\b",
    re.I)

# Facts that have one value at a time: a newer value replaces the older one.
_ONE_VALUE = (
    re.compile(r"^(?:(?:the )?user['’]s|my) (?P<key>(?:(?:full|first|last|e-?mail|phone|home|work|postal) )?"
               r"(?:name|e-?mail|phone(?: number)?|address|birthday|date of birth|age|employer|job(?: title)?|"
               r"city|country|time ?zone)|(?:favou?rite|preferred|current|main|primary) [\w -]{2,40}?) (?:is|are) (?P<val>.+)", re.I),
    re.compile(r"^(?:(?:the )?user['’]s|my) (?P<key>home) is in (?P<val>.+)", re.I),
    re.compile(r"^(?:(?:the )?user|i) (?:currently |now )?(?P<key>lives?|resides?|(?:is|am) based) (?:in|at) (?P<val>.+)", re.I),
    re.compile(r"^(?:(?:the )?user|i) (?P<key>is|am) (?P<val>\d{1,3} years old.*)", re.I),
)

# Opposite sentiment / stance verbs on the same subject replace each other.
_OPPOSITES = (
    ("like", "dislike"),
    ("love", "hate"),
    ("enjoy", "dislike"),
    ("enjoy", "hate"),
    ("prefer", "avoid"),
    ("want", "avoid"),
)


def words(text: object) -> list[str]:
    return [word.casefold().replace("’", "'").rstrip("'") for word in
            _WORD.findall(unicodedata.normalize("NFKC", str(text or "")))]


def content_words(text: object) -> set[str]:
    """The words that carry the meaning of a statement."""
    found = set()
    for word in words(text):
        word = word.removesuffix("'s")
        if _UNSPACED.search(word) and len(word) > 2:
            found.update(word[at:at + 2] for at in range(len(word) - 1))
        elif word and word not in _STOPWORDS and (len(word) > 1 or word.isdigit() or not word.isascii()):
            found.add(word)
    return found


def alike(left: str, right: str) -> bool:
    """The same word in another form: like and likes, trabalho and trabalha."""
    if left == right:
        return True
    if left[:3] != right[:3] or any(char.isdigit() for char in left + right):
        return False
    if left + "s" == right or right + "s" == left:
        return True
    stem = 0
    for a, b in zip(left, right):
        if a != b:
            break
        stem += 1
    return stem >= 4 and max(len(left), len(right)) - stem <= 3


def _only_in(first: set[str], second: set[str]) -> set[str]:
    return {word for word in first if not any(alike(word, other) for other in second)}


def shared_words(first: object, second: object) -> int:
    left = content_words(first)
    return len(left) - len(_only_in(left, content_words(second)))


def _language_words(text: object) -> list[str]:
    """The words that can show the language. Acronyms and capitals inside a sentence are names."""
    shown = []
    for sentence in re.split(r"[.!?]\s+", unicodedata.normalize("NFKC", str(text or ""))):
        shown += [word for at, word in enumerate(_WORD.findall(sentence))
                  if word[0].islower() or at == 0 and not (len(word) > 1 and word.isupper())]
    return words(" ".join(shown))


def _is_portuguese(text: object) -> bool:
    shown = _language_words(text)
    before_no = shown[:shown.index("no")] if "no" in shown else shown
    portuguese = _PORTUGUESE.intersection(shown) | _PORTUGUESE_BEFORE_NO.intersection(before_no)
    return len(portuguese) > len(_OTHER_NO_LANG.intersection(shown))


def _negations(text: object) -> set[str]:
    """The words that turn a statement into its opposite. ``content_words`` leaves "no" out."""
    found = _NEGATION.intersection(words(text))
    return found - {"no"} if "no" in found and _is_portuguese(text) else found


def _are_opposites(left: str, right: str) -> bool:
    for a, b in _OPPOSITES:
        if (alike(left, a) and alike(right, b)) or (alike(left, b) and alike(right, a)):
            return True
    return False


def _one_value_fact(text: str) -> tuple[str, set[str]] | None:
    text = " ".join(str(text or "").split())
    for pattern in _ONE_VALUE:
        match = pattern.match(text)
        if match:
            key = match.group("key").casefold().replace("favourite", "favorite").replace("e-mail", "email")
            canonical = {
                "home": "lives", "live": "lives", "reside": "lives", "resides": "lives",
                "is based": "lives", "am based": "lives", "am": "is",
            }.get(key, key)
            return canonical, content_words(match.group("val"))
    return None


def same_fact(first: str, second: str) -> bool:
    """Whether two statements say the same thing in slightly different words."""
    if bool(_negations(first)) != bool(_negations(second)):
        return False
    left, right = content_words(first), content_words(second)
    if bool(left and right) and not _only_in(left, right) and not _only_in(right, left):
        return True
    one_left, one_right = _one_value_fact(first), _one_value_fact(second)
    return bool(
        one_left and one_right and one_left[0] == one_right[0]
        and one_left[1] and one_right[1]
        and not _only_in(one_left[1], one_right[1])
        and not _only_in(one_right[1], one_left[1])
    )


def covers(text: object, other: object) -> bool:
    """Whether ``text`` has every content word of ``other``."""
    return not _only_in(content_words(other), content_words(text))


def adds_detail(newer: str, older: str) -> bool:
    """Whether ``newer`` repeats all of ``older`` and says more.

    Two shared words are not enough: "Likes Python" and "Uses Python at work"
    stay separate.
    """
    new, old = content_words(newer), content_words(older)
    return (len(old) >= 3 and not _only_in(old, new) and bool(_only_in(new, old))
            and _negations(newer) == _negations(older))


def _one_value_key(text: str) -> str | None:
    fact = _one_value_fact(text)
    return fact[0] if fact else None


def is_addition(said: str) -> bool:
    """Whether the user adds a fact beside another one: "I speak English too"."""
    return bool(_ADDITION.search(said))


def updates(newer: str, older: str, said: str = "") -> bool:
    """Whether ``newer`` states the present value of what ``older`` describes.

    ``said`` is the user's message. A word such as "now" or "moved" in it shows
    a change; "also" or "another" shows a second fact beside the first.
    """
    if same_fact(newer, older):
        return False
    key = _one_value_key(newer)
    if key is not None and key == _one_value_key(older):
        return True
    new, old = content_words(newer), content_words(older)
    only_new, only_old = _only_in(new, old), _only_in(old, new)
    if new and old and only_new | only_old <= _NEGATION:
        return True  # "eats meat" and "does not eat meat"
    if not only_old and _ENDED.search(newer) and not _ENDED.search(older):
        return True  # "is vegetarian" and "eats fish and is no longer vegetarian"
    if is_addition(said):
        return False
    shared = len(new) - len(only_new)
    if shared >= 1 and len(only_new) == 1 and len(only_old) == 1:
        if _are_opposites(next(iter(only_new)), next(iter(only_old))):
            return True  # "I like coffee" and "I dislike coffee"
    if shared >= 2 and only_new and only_old and all(word.isdigit() for word in only_new | only_old):
        return True  # the same statement with another number, such as an age
    return bool(_CHANGE.search(said)) and shared > 0 and shared / max(len(new), len(old)) >= 0.5


# Words that frame a statement of the user's name. The rest of it is the name.
_NAME_FRAME = frozenset(
    "name names named called call appears appear seems seem username usernames login account handle "
    "full first last real wants prefers likes".split())
_NAME_KINDS = {"name": "name", "named": "name", "called": "name", "username": "username", "login": "username"}


def _user_name(text: object) -> tuple[str, set[str]] | None:
    """("name" or "username", its words) if the text says what the user is called."""
    found = [word for part in words(text) for word in re.findall(r"[^\W_]+", part.removesuffix("'s"))]
    for word in found:
        if word in _NAME_KINDS:
            break
        if word not in _NAME_FRAME and word not in _STOPWORDS and len(word) > 1:
            return None  # the name of something else, as in "has a daughter named Rita"
    else:
        return None
    name = {word for word in found if word not in _NAME_FRAME and word not in _STOPWORDS and len(word) > 1}
    return (_NAME_KINDS[word], name) if name else None


def same_name(newer: str, older: str) -> bool:
    """Both name the user, and the older text has the same name or a fuller one."""
    new, old = _user_name(newer), _user_name(older)
    return bool(new and old and new[0] == old[0] and (new[1] == old[1] or new[1] < old[1] and _plain_name(old[1])))


def fuller_name(newer: str, older: str) -> bool:
    """Whether ``newer`` completes the name in ``older``: "Alex", then "Alex Morgan"."""
    new, old = _user_name(newer), _user_name(older)
    return bool(new and old and new[0] == old[0] and old[1] < new[1] and _plain_name(new[1]))


def _plain_name(name: set[str]) -> bool:
    return len(name) <= 4 and all(word.isalpha() for word in name)


# ── What the user said about themselves ──────────────────────────────────────

_FIRST_PERSON = re.compile(
    r"\b(?:i|i['’](?:m|ve|d|ll)|my|mine|me|myself|we|we['’](?:re|ve)|our|ours|us|"
    r"eu|meu|minha|meus|minhas|sou|estou|tenho|moro|vivo|trabalho|estudo|gosto|prefiro|uso|falo|nasci|chamo-me|"
    r"yo|mi|mis|soy|estoy|tengo|trabajo|prefiero|hablo|nací|"
    r"je|mon|ma|mes|suis|habite|"
    r"ich|mein|meine|meinen|bin|habe|wohne|arbeite|"
    r"io|mio|mia|sono|ho|abito|lavoro|ik|mijn|ben)\b|\bj['’]|\bm['’]appelle|我|私|僕|俺|나는|저는|제",
    re.I)
_HOW_TO = re.compile(
    r"\b(?:how (?:do|can|could|should|would|might) (?:i|we)|como (?:eu |é que (?:eu )?)?(?:faço|posso|consigo|devo)|"
    r"cómo (?:puedo|hago|debo)|comment (?:puis-je|je (?:peux|dois|fais)|faire)|wie (?:kann|mache|soll|muss) ich|"
    r"come (?:posso|faccio|devo)|hoe (?:kan|moet|maak) ik)\b", re.I)
_STANDING = re.compile(
    r"\b(?:always|never|from now on|in (?:the )?future|whenever|every time|please don['’]t|call me|"
    r"sempre|nunca|a partir de agora|de agora em diante|chama-me|siempre|a partir de ahora|ll[áa]mame|"
    r"toujours|jamais|désormais|immer|niemals|ab jetzt|nenn mich)\b", re.I)
_ENGLISH = re.compile(r"\b(?:the|and|is|are|you|it|this|that|with|of|to)\b", re.I)
_REQUEST = re.compile(
    r"^(?:(?:please|ok|okay|hey|hi|so|now|then|and|but)[, ]+)*(?:"
    r"who|what|where|when|why|how|which|do|does|did|can|could|would|will|is|are|should|"
    r"show|list|find|search|tell|summari[sz]e|open|read|write|create|make|give|explain|fix|translate|"
    r"check|help|add|run|generate|send|delete|remove|update|look|compare|draft|"
    r"if|unless|suppose|imagine|assuming|se|caso|si|wenn|falls|"
    r"i (?:need|want|would like|wish)(?: for)? (?:you|a|an|the|some|this|that|to (?:know|see|ask|understand|find))|"
    r"i['’]d like (?:you|a|an|the|some|to (?:know|see|ask|understand|find))|"
    r"i(?:['’]m| am) (?:looking for|trying|getting|wondering|asking)|i have (?:a|another|some) questions?"
    r")\b", re.I)
_SENTENCE_END = re.compile(r"[.!?;。！？；\n]+(?=\s|$|[^\x00-\x7f])|\n+")


def _sentences(text: str) -> list[tuple[int, int, str]]:
    """(start, end, end mark) of each sentence.

    "I'm allergic to nuts, so what can I bake?" is a statement and a question.
    """
    spans, start = [], 0
    for match in _SENTENCE_END.finditer(text):
        comma = text.rfind(",", start, match.start())
        if comma > 0 and re.search("[?？]", match.group(0)):
            spans.append((start, comma, ""))
            start = comma + 1
        spans.append((start, match.start(), match.group(0)))
        start = match.end()
    spans.append((start, len(text), ""))
    return [(a, b, mark) for a, b, mark in spans if text[a:b].strip()]


def _states_something(sentence: str, mark: str) -> bool:
    if "?" in mark or "？" in mark:
        return False
    sentence = sentence.strip()
    if _STANDING.search(sentence):
        return True
    if _REQUEST.match(sentence):
        return False
    return bool(_FIRST_PERSON.search(sentence)) or not _ENGLISH.search(sentence)


def statement_containing(quote: object, user_messages: Iterable[str]) -> str | None:
    """The user message in which ``quote`` is a statement, or None.

    The quote has to be exact, and a question or a request is no evidence for
    its own answer.
    """
    if not isinstance(quote, str):
        return None
    quote = " ".join(quote.split()).strip(" \"'“”‘’").rstrip(".!;。！；").casefold()
    if len(quote.split()) < 2 and (quote.isascii() or len(quote) < 4):
        return None
    for message in user_messages:
        text = " ".join(str(message or "").split())
        # casefold() can change the length, so offsets are taken in folded text.
        folded = text.casefold()
        position = folded.find(quote)
        while position >= 0:
            touched = [span for span in _sentences(folded) if span[0] < position + len(quote) and span[1] > position]
            if touched and all(_states_something(folded[a:b], mark) for a, b, mark in touched):
                return text
            position = folded.find(quote, position + 1)
    return None


def statement_behind(fact: str, user_messages: Iterable[str]) -> str | None:
    """The user message with a statement that ``fact`` sums up, or None.

    Small models paraphrase instead of quoting. One word may be the model's own,
    such as "lives" for "I moved to", but never a name or a number.
    """
    meaning = content_words(fact)
    for message in user_messages:
        message = str(message or "")
        for start, end, mark in _sentences(message):
            own = _only_in(meaning, content_words(message[start:end]))
            if len(own) < min(2, len(meaning)) and _states_something(message[start:end], mark) and not any(
                    word.capitalize() in fact.split()[1:] or not word.isalpha() for word in own):
                return message
    return None


def asks_about_themselves(text: str) -> bool:
    """A question whose answer can depend on who asks, such as "Which car do I drive?".

    "How do I sort a list?" has the same answer for everybody.
    """
    return bool(re.search(r"[?？]", text) and _FIRST_PERSON.search(text) and not _HOW_TO.search(text))


def says_something_personal(text: object) -> bool:
    """A cheap check for a message that may hold a lasting fact about its author.

    It only decides whether asking a model is worth it, so a miss costs little:
    the message is read again together with the next ones.
    """
    text = str(text or "")[:4000]
    return any(_states_something(text[a:b], mark) and (_FIRST_PERSON.search(text[a:b]) or _STANDING.search(text[a:b]))
               for a, b, mark in _sentences(text))


def related(text: str, entries: Iterable[Mapping], limit: int) -> list[Mapping]:
    """The entries that share the most content with ``text``, best first."""
    query = content_words(text)
    ranked = []
    for entry in entries:
        own = content_words(entry.get("text"))
        shared = len(own) - len(_only_in(own, query))
        if shared:
            ranked.append((shared / len(own), entry.get("timestamp") or 0, entry))
    ranked.sort(key=lambda item: item[:2], reverse=True)
    return [entry for _, _, entry in ranked[:limit]]


_LEARNED_REQUEST = re.compile(r"user (?:wants|would like|asked for|needs) (?:an?|the|to be) .*\b(?:remind\w*|alarm)\b", re.I)


def learned_request(entry: dict) -> bool:
    """Whether a chat was learned from wrongly: "User wants a daily water reminder" gets set up again later."""
    return entry.get("source") == "auto" and bool(_LEARNED_REQUEST.match(str(entry.get("text") or "")))
