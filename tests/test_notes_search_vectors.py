"""Token rules of the agent's notes search, pinned against tests/fixtures/notes_search_vectors.json.

The panel's matching rules are checked by tests/notesSearch.test.mjs using the
match vectors in the same file. The panel does not use this tokenizer; the
singular rule it shares with this tokenizer is checked in that test.
The matching branch of do_manage_notes is covered by test_manage_notes_search_contract.py.
"""

import json
from pathlib import Path

from src.tools.notes import _search_tokens

VECTORS = json.loads(
    (Path(__file__).parent / "fixtures" / "notes_search_vectors.json").read_text(encoding="utf-8")
)


def test_search_tokens_matches_shared_vectors():
    for case in VECTORS["tokens"]:
        assert _search_tokens(case["query"]) == case["tokens"], case["name"]
