"""IMAP search shared by the email page and the assistant's email tools."""
from __future__ import annotations


def quote(value: str) -> str:
    return '"' + str(value or "").replace("\\", "\\\\").replace('"', '\\"') + '"'


def _any_of(keys: list[str]) -> str:
    expr = keys[0]
    for key in keys[1:]:
        expr = f"OR ({expr}) ({key})"
    return expr


def criteria_for_terms(terms: list[str]) -> str:
    """Every term has to appear, each in any of the places people search for."""
    if not terms:
        return "ALL"
    term_exprs = []
    for term in terms:
        q = quote(term)
        # Search both sides of the conversation, plus subject and body.
        # Some providers do not include MIME part headers in TEXT searches, so
        # name both filename-bearing headers to find attachments.
        keys = [f"{key} {q}" for key in (
            "FROM", "TO", "CC", "SUBJECT", "TEXT", "HEADER Content-Disposition", "HEADER Content-Type")]
        term_exprs.append(f"({_any_of(keys)})")
    return "(" + " ".join(term_exprs) + ")"


def uid_search(conn, criteria: str):
    if criteria.isascii():
        return conn.uid("SEARCH", None, criteria)
    # imaplib encodes text as ASCII and raises on "café".
    return conn.uid("SEARCH", "CHARSET", "UTF-8", criteria.encode("utf-8"))
