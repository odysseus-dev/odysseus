"""Forward-only helpers for permissive text grammars.

These helpers retain the existing regular expressions as anchored token
parsers while preventing ``re.search`` from retrying the same token suffix at
every embedded prefix.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Match, Pattern


def iter_prefixed_token_matches(
    text: str,
    candidate_re: Pattern[str],
    anchored_re: Pattern[str],
    token_tail_re: Pattern[str],
) -> Iterator[Match[str]]:
    """Yield legacy greedy matches after testing one prefix per token.

    ``anchored_re`` must start with the same fixed prefix recognized by
    ``candidate_re``. ``token_tail_re`` describes characters that the
    anchored grammar can consume after that prefix. If the first prefix in
    such a token cannot match, a later embedded prefix cannot match either:
    its suffix was already available to the first attempt. Advancing to the
    token boundary makes failed scans linear without changing successful
    greedy captures.
    """
    pos = 0
    while candidate := candidate_re.search(text, pos):
        match = anchored_re.match(text, candidate.start())
        if match is not None:
            yield match
            pos = match.end()
            continue
        tail = token_tail_re.match(text, candidate.end())
        pos = max(candidate.end(), tail.end() if tail is not None else candidate.end())


def has_prefixed_token_match(
    text: str,
    candidate_re: Pattern[str],
    anchored_re: Pattern[str],
    token_tail_re: Pattern[str],
) -> bool:
    """Return whether ``iter_prefixed_token_matches`` yields a match."""
    return next(
        iter_prefixed_token_matches(text, candidate_re, anchored_re, token_tail_re),
        None,
    ) is not None
