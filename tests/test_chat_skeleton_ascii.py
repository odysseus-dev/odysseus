from pathlib import Path

from tests.helpers.asset_versions import asset_version


ROOT = Path(__file__).resolve().parents[1]


def test_chat_skeleton_ascii_overlay_is_wired():
    js = (ROOT / "static/js/sessions.js").read_text(encoding="utf-8")
    assert "_SESSION_ASCII_RAMP" in js
    assert "function _mountSessionLoadingAscii(pre)" in js
    assert "session-loading-ascii" in js
    assert "_mountSessionLoadingAscii(ascii)" in js
    assert ".session-skeleton-line" in js
    assert "prefers-reduced-motion" in js
    assert "clipPath" in js


def test_chat_skeleton_ascii_css_and_cache_tokens():
    css = (ROOT / "static/css/01-agent-chat.css").read_text(encoding="utf-8")
    index = (ROOT / "static/index.html").read_text(encoding="utf-8")
    sw = (ROOT / "static/sw.js").read_text(encoding="utf-8")
    token = asset_version("app.js")

    assert ".session-loading-ascii" in css
    assert "position: absolute;" in css
    assert ".session-loading-skeleton.ascii-ready .session-skeleton-line" in css
    assert "@media (prefers-reduced-motion: reduce)" in css
    assert f"01-agent-chat.css?v={token}" in index
    assert f"01-agent-chat.css?v={token}" in sw
    assert "odysseus-v1600-pr40-editor-precache" in sw
