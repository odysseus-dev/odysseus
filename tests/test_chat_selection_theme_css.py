from tests.helpers.stylesheets import app_css


def test_chat_bubble_selection_uses_the_theme_accent():
    css = app_css()
    assert ".msg ::selection," in css
    assert ".msg::selection {" in css
    assert "background-color: var(--red);" in css
    assert "background-color: color-mix(in srgb, var(--red) 55%, transparent);" in css


def test_user_chat_bubble_uses_the_theme_bubble_variables():
    css = app_css()
    selector = ".msg-user {"
    assert selector in css
    block = css[css.index("    .msg-user {"):css.index("    .msg-user {") + 420]
    assert "var(--user-bubble-bg" in block
    assert "var(--bubble-border, var(--border))" in block
    assert ".msg-user.msg-user-queued {" in css
