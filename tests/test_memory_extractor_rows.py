"""Damaged rows in the store never stop learning or tidying."""
from services.memory.remember import keep_statement
from services.memory.tidy import fingerprint


def test_the_fingerprint_skips_invalid_rows():
    entry = {"id": "1", "text": "User likes small PRs.", "category": "preference"}

    assert fingerprint([entry, "bad-row", None]) == fingerprint([entry])


def test_the_duplicate_check_skips_invalid_rows():
    existing = ["bad-row", {"id": "1", "text": "User likes small pull requests."}, None, {"id": "2"}]

    kept = keep_statement(existing, {"id": "3", "text": "User likes small pull requests"})

    assert (kept.outcome, kept.entry["id"], len(existing)) == ("known", "1", 4)
