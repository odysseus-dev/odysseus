from pathlib import Path

from tests.helpers.asset_versions import asset_ref

ROOT = Path(__file__).resolve().parents[1]
CHAT = (ROOT / "static" / "js" / "chat.js").read_text()
APP = (ROOT / "static" / "app.js").read_text()
INDEX = (ROOT / "static" / "index.html").read_text()


def test_inline_edit_registers_a_pending_submit():
    assert "window.__odysseusMessageEdit" in CHAT
    assert CHAT.count("_setPendingMessageEdit(() => saveBtn.click())") == 2
    assert "_setPendingMessageEdit(null)" in CHAT


def test_send_button_submits_an_open_message_edit():
    assert "if (window.__odysseusMessageEdit)" in APP
    assert "Send edited message" in APP
    assert "window.__odysseusMessageEdit.submit()" in APP


def test_chat_modules_bumped_for_the_edit_send_fix():
    assert asset_ref("/static/app.js") in INDEX
    assert asset_ref("/static/js/chat.js") in INDEX
