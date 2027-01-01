"""Recognize a sentence about the text of the reply itself.

"I've shortened the paragraph and fixed two typos:" describes what the reader
sees next, so no tool call has to support it. A sentence that could mean a file,
a record or anything else outside the reply is not covered here.
"""
from __future__ import annotations

import re

_WRITING = re.compile(r"\b(?:created|added|updated|edited|modified|wrote|written|fixed)\b", re.I)
_PART_OF_A_TEXT = re.compile(
    r"\b(?:texts?|words?|sentences?|paragraphs?|wording|phras(?:e|es|ing)|tone|typos?|spelling|grammar|punctuation|"
    r"greeting|closing|introduction|intro|conclusion|headings?|headline|bullets?|sections?|examples?|explanations?|"
    r"jokes?|poems?|haikus?|verses?|stanzas?|rhymes?|lyrics|stor(?:y|ies)|essays?|translations?|"
    r"versions?|comparisons?|tables?|outlines?|summar(?:y|ies)|columns?|rows?)\b", re.I)
# These can also be in a file, so the reply has to show the code.
_PART_OF_CODE = re.compile(
    r"\b(?:code|snippets?|functions?|methods?|class(?:es)?|loops?|variables?|parameters?|arguments?|"
    r"comments?|docstrings?|type\s+hints?|quer(?:y|ies)|regex|error\s+handling|bugs?)\b", re.I)
_OUTSIDE_THE_REPLY = re.compile(
    r"\b(?:files?|folders?|director(?:y|ies)|disk|workspace|projects?|repositor(?:y|ies)|repo|branch(?:es)?|commits?|"
    r"scripts?|modules?|tests?|databases?|servers?|services?|(?:web)?sites?|pages?|settings?|config(?:uration)?s?|"
    r"documents?|docs?|notes?|checklists?|memory|memories|tasks?|to-?dos?|calendar|events?|appointments?|meetings?|"
    r"reminders?|contacts?|chats?|conversations?|sessions?|skills?|themes?|e-?mails?|messages?|inbox|drafts?|"
    r"images?|pictures?|photos?|account|library|spreadsheets?|sheets?)\b", re.I)
_CODE_BLOCK = re.compile(r"^\s*(?:```|~~~)", re.M)
_ENOUGH_OTHER_WORDS = 8


def describes_the_reply(claim: str, statement: str, reply: str) -> bool:
    """Whether *claim*, a part of *statement*, is about writing that *reply* shows."""
    if not _WRITING.search(claim) or _OUTSIDE_THE_REPLY.search(claim):
        return False
    if _PART_OF_CODE.search(claim):
        return bool(_CODE_BLOCK.search(reply))
    if not _PART_OF_A_TEXT.search(claim):
        return False
    return len(reply.replace(statement, " ", 1).split()) >= _ENOUGH_OTHER_WORDS
