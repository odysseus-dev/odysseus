"""Regression for #1809: document library counters must update after delete.

documentLibrary.js is a browser module with several DOM-only imports, so this
guards the relevant wiring at the source level. A single-card delete used to
remove the card and decrement `_libraryTotal`, but the header/chips render from
`_libraryLanguages`, which stayed stale until a full library refetch.
"""

from pathlib import Path


LIBRARY_DIR = Path(__file__).resolve().parent.parent / "static/js/document/ui/library"


def _read(name: str) -> str:
    return (LIBRARY_DIR / name).read_text(encoding="utf-8")


def _between(text: str, start: str, end: str) -> str:
    begin = text.index(start)
    finish = text.index(end, begin)
    return text[begin:finish]


def test_single_delete_updates_language_counters_and_chips():
    view_text = _read("documentsView.js")
    actions_text = _read("documentActions.js")

    helper = _between(
        view_text,
        "function removeDocumentFromState(docId)",
        "function renderLoadMore()",
    )
    assert "_languages[lang]" in helper
    assert "delete _languages[lang]" in helper
    assert "renderStats();" in helper
    assert "renderLangChips();" in helper

    delete_body = actions_text[actions_text.index("async function deleteSingle(docId, card, onRemoved)"):]
    assert "onRemoved?.(docId);" in delete_body
    assert view_text.count("actions.deleteSingle(doc.id, card, removeDocumentFromState)") >= 2


def test_library_sort_options_have_distinct_icons():
    text = _read("sortPicker.js")

    assert "export const LIBRARY_SORT_ICONS = Object.freeze({" in text
    for value in ("recent", "oldest", "most-messages", "most-sources", "edits", "alpha"):
        assert f"{value}:" in text or f"'{value}':" in text
    assert "librarySortIcon(option.value)" in text
    assert "librarySortIcon(selected?.value)" in text
