from pathlib import Path


def test_welcome_chat_input_sits_higher():
    css = Path("static/css/01-agent-chat.css").read_text(encoding="utf-8")
    assert ".chat-container.welcome-active .chat-input-bar" in css
    assert "margin-bottom:calc(30vh + 20px);" in css
    assert "margin-bottom:20px;" in css


def test_welcome_and_composer_lift_together_on_first_paint():
    css = Path("static/css/11-tasks.css").read_text(encoding="utf-8")
    index = Path("static/index.html").read_text(encoding="utf-8")
    sw = Path("static/sw.js").read_text(encoding="utf-8")

    assert "@keyframes welcome-enter-slow" in css
    assert "translate(-50%, calc(-50% + 40px))" in css
    assert "animation: welcome-enter-slow 0.82s cubic-bezier(0.42, 0, 0.58, 1) both;" in css
    assert "transform: translateY(40px);" in css
    assert "transform 0.82s cubic-bezier(0.42, 0, 0.58, 1)" in css
    assert "body:not(.welcome-ready) .chat-container.welcome-active .chat-input-bar" in css
    assert "11-tasks.css?v=20261128contacts1" in index
    assert "11-tasks.css?v=20261128contacts1" in sw


def test_mobile_composer_keeps_safe_area_out_of_its_inner_padding():
    css = Path("static/css/01-agent-chat.css").read_text(encoding="utf-8")
    index = Path("static/index.html").read_text(encoding="utf-8")
    sw = Path("static/sw.js").read_text(encoding="utf-8")

    assert "padding-bottom: calc(10px + env(safe-area-inset-bottom, 0px));" not in css
    marker = "Keep the composer's inner padding flat"
    assert marker in css
    block = css[css.index(marker):css.index(marker) + 700]
    assert "padding-bottom: 10px;" in block
    assert "01-agent-chat.css?v=20261125browsersettings1" in index
    assert "01-agent-chat.css?v=20261125browsersettings1" in sw
