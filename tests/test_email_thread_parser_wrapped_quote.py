"""A Gmail/missive reply can wrap its <blockquote> in a div that has no
new-reply content of its own. The parser must recover the top reply from
outside that wrapper and attribute the first quoted turn to the immediate
writer, not to a sender from an older nested quote.
"""
from src.email_thread_parser import parse_thread


def test_wrapped_quote_keeps_outer_reply_and_immediate_attribution():
    html = (
        "<div>"
        "<div>Newest reply from the current writer.</div>"
        "<div class='missive_signature'>Synthetic signature</div>"
        "<div>On May 2, 2026 at 1:29 PM, Alice Example "
        "&lt;alice@example.com&gt; wrote:</div>"
        "<div class='missive_quote'><blockquote type='cite'>"
        "<div>Immediate previous message.</div>"
        "<div>On May 1, 2026 at 9:00 AM, Bob Example "
        "&lt;bob@example.com&gt; wrote:</div>"
        "<blockquote><div>Oldest nested message.</div></blockquote>"
        "</blockquote></div>"
        "</div>"
    )

    turns = parse_thread(html, None)

    assert turns is not None
    by_level = {turn["level"]: turn for turn in turns}
    assert 0 in by_level and 1 in by_level
    assert "Newest reply from the current writer." in by_level[0]["body_html"]
    assert "Immediate previous message." not in by_level[0]["body_html"]
    assert "Immediate previous message." in by_level[1]["body_html"]
    assert "Alice Example" in by_level[1]["meta"]
    assert "alice@example.com" in by_level[1]["meta"]
    assert "Bob Example" not in by_level[1]["meta"]
    assert "bob@example.com" not in by_level[1]["meta"]
