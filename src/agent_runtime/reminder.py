"""One reminder for a model that ends its turn without the tool call it owes.

Smaller models often write "I will list your notes" and stop, or report a
change that they never made.
"""
import re

CALL_REMINDER = ('No tool call was made for what you just wrote. If the request needs one, make it now '
                 'instead of describing it. If it does not, reply only with OK.')

# "I'll check your calendar.", but not "Let me know" or "I'll be happy to help".
_ANNOUNCEMENT = re.compile(
    r"(?:^|[.!?:\n]\s*)(?:(?:sure|ok|okay|certainly|of course|great|first|next|now|then|claro|natürlich)\W+)*"
    r"(?:(?:let me|i['’]ll|i will|i['’]m going to|i am going to)\s+(?:now |first |quickly |just |go ahead and )?"
    r"(?!know\b|be\b|explain\b|help\b|keep\b|assume\b|not\b|remember\b|wait\b|need\b)|"
    r"(?:vou|deixa-me|deixe-me|voy a|d[ée]jame|je vais|laisse-moi|ich werde|lass mich)\s+|"
    r"(?:让我|我来|我将|我会)(?!知道))"
    r"(?:[^.!?\n]|[.](?=\w)){2,160}[.:…!]*\s*$", re.I)


_NOTHING_TO_ADD = re.compile(r'\W*(?:ok(?:ay)?)?\W*', re.I)


def announces_a_call(text: str) -> bool:
    """Whether the last thing the text says is what the model is about to do."""
    return bool(_ANNOUNCEMENT.search(text.rstrip()[-400:]))


def after_reminder(first: str, second: str) -> str:
    """What a second answer without a call adds to the first one."""
    if not announces_a_call(first) or _NOTHING_TO_ADD.fullmatch(second) or second.strip() == first.strip():
        return ''
    return '\n\n' + second.strip()
