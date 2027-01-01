"""Keep page-wide :has() rules off the chat streaming path.

Chromium re-checks ``body:has(...)`` whenever the DOM changes. Several of these
rules made it restyle the whole page for every streamed update, and a single
one is enough to bring the full cost back.
"""
import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
CSS_DIR = ROOT / "static/css"

# Phone-only, and measured to leave streaming alone.
ALLOWED_PAGE_WIDE_HAS = {
    "body:has(.ge-ai-command:not(.ge-ai-command-collapsed)) .ge-editor-footer.ge-footer-floating",
}


def _selectors(css: str) -> set[str]:
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    found = set()
    for prelude in re.findall(r"([^{};]+)\{", css):
        # Split the selector list on its top-level commas only.
        depth, start = 0, 0
        for i, char in enumerate(prelude + ","):
            depth += (char == "(") - (char == ")")
            if char == "," and depth == 0:
                found.add(" ".join(prelude[start:i].split()))
                start = i + 1
    return found


def test_no_new_page_wide_has_rules():
    page_wide = set()
    for sheet in sorted(CSS_DIR.glob("*.css")):
        for selector in _selectors(sheet.read_text(encoding="utf-8")):
            if re.match(r"(?:html|body|:root)[^\s>~+(]*:has\(", selector):
                page_wide.add(selector)
    assert page_wide == ALLOWED_PAGE_WIDE_HAS


def test_replacement_selectors_match_the_page_structure():
    """The sibling selectors rely on where these elements sit under body."""
    html = (ROOT / "static/index.html").read_text(encoding="utf-8")
    order = [
        html.index('<button class="hamburger-btn" id="hamburger-btn"'),
        html.index('<nav class="sidebar" id="sidebar"'),
        html.index('<main class="chat-container'),
        html.index('<div id="toast" class="toast"'),
    ]
    assert order == sorted(order)

    versions = (ROOT / "static/js/document/ui/history/versionHistory.js").read_text(encoding="utf-8")
    assert "document.body.appendChild(panel);" in versions
    notes = (ROOT / "static/js/features/notes/ui/panel.js").read_text(encoding="utf-8")
    assert "backdrop.appendChild(pane);\n    document.body.appendChild(backdrop);" in notes

    chat = _selectors((CSS_DIR / "01-agent-chat.css").read_text(encoding="utf-8"))
    docs = _selectors((CSS_DIR / "05-documents.css").read_text(encoding="utf-8"))
    assert {
        ".sidebar.right-side ~ main .incognito-indicator",
        "body > .toast:has(~ .notes-pane-backdrop > .modal-right-docked)",
    } <= chat
    assert {
        ".hamburger-btn:has(~ .compare-active)",
        ".hamburger-btn:has(~ .doc-version-panel:not(.hidden))",
        ".hamburger-btn:has(~ .notes-pane-backdrop > #notes-pane)",
    } <= docs
