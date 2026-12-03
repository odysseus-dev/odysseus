from tests.helpers.stylesheets import app_css


def test_chat_bubble_selection_uses_the_theme_accent():
    css = app_css()
    assert ".msg ::selection," in css
    assert ".msg::selection {" in css
    assert "background-color: var(--red);" in css
    assert "background-color: color-mix(in srgb, var(--red) 55%, transparent);" in css


def test_user_chat_bubble_is_tinted_with_the_theme_accent():
    css = app_css()
    selector = ".msg.msg-user:not(.msg-user-queued) {"
    assert selector in css
    block = css[css.index(selector):css.index(selector) + 320]
    assert "background-color: color-mix(in srgb, var(--red) 25%, #000);" in block
    assert "border-color: var(--red);" in block
    assert ".msg.msg-user:not(.msg-user-queued) .body {" in css
    assert "color: #fff;" in css
