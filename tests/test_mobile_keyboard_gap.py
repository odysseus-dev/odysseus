"""With the on-screen keyboard open, the page follows the area iOS leaves visible."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_open_keyboard_page_follows_the_visible_area():
    css = (ROOT / "static/css/00-tokens.css").read_text(encoding="utf-8")
    rule = re.search(r"html\.keyboard-open body \{(.*?)\n  \}", css, re.S).group(1)
    assert "position: fixed" in rule
    assert "top: var(--keyboard-viewport-top, 0px)" in rule
    assert "'--keyboard-viewport-top', vv.offsetTop + 'px'" in (ROOT / "static/js/init.js").read_text(encoding="utf-8")


def test_phone_windows_share_the_notes_height():
    tokens = (ROOT / "static/css/00-tokens.css").read_text(encoding="utf-8")
    assert "--sheet-height: calc(var(--screen-height) - var(--sheet-top));" in tokens
    for name in ("css/17-research.css", "css/18-whatsapp.css", "js/liveBrowser.js"):
        text = (ROOT / "static" / name).read_text(encoding="utf-8")
        assert "95dvh" not in text and "var(--sheet-height)" in text
        assert "margin-bottom: calc(-1 * env(safe-area-inset-bottom, 0px)) !important" not in text


def test_keyboard_is_noticed_when_the_window_height_shrinks_with_it():
    script = (ROOT / "static/js/init.js").read_text(encoding="utf-8")
    assert "Math.max(window.innerHeight, root.clientHeight) - vv.height > 120" in script
    tokens = (ROOT / "static/css/00-tokens.css").read_text(encoding="utf-8")
    below, keyboard = tokens.index(":root.below-status-bar {"), tokens.index(":root.keyboard-open { --screen-height")
    assert below < keyboard


def test_theme_window_shares_the_phone_sheet_height():
    css = (ROOT / "static/css/02-compare.css").read_text(encoding="utf-8")
    theme = css[css.index("#theme-popup {"):]
    assert "height: var(--sheet-height) !important" in theme[:theme.index("}")]
