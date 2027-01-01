from pathlib import Path


def test_search_and_answer_bubbles_use_the_agent_rail_connector():
    css = Path("static/css/03-agent-chat.css").read_text(encoding="utf-8")

    assert ".searxng-search-preview:has(+ .msg-ai)" in css
    assert ".msg-ai:has(+ .msg-ai.msg-continuation)" in css
    assert ".ask-user-card.ask-user-card-attached" in css
    assert "overflow: visible;" in css
    assert "left: 20px;" in css
    assert "top: 100%;" in css
    assert "width: 2px;" in css
    assert "height: 18px;" in css
    assert "color-mix(in srgb, var(--red) 18%, transparent)" in css
    assert "pointer-events: none;" in css
