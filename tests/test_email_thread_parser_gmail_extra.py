"""Gmail replies sent from some clients put the new reply in a top-level
<div> and the quoted history in a sibling div.gmail_extra, where the
"On <date>, <sender> wrote:<br>" attribution sits next to the blockquote.

The parser used to look only at the blockquote's immediate parent for the
new reply, found just the attribution line there, and dropped the real new
message, so the reader showed the previous email as the latest one.
"""
from src.email_thread_parser import parse_thread


HTML = (
    "<div>"
    "<p>Hi Sam,</p>"
    "<p>Newest reply: the report is attached.</p>"
    "<p>Visits on request are fine. On balance the plan works.</p>"
    "<ul><li>Item one on the list.</li></ul>"
    "<p>Thanks,</p>"
    "</div><br>"
    "<div class='gmail_extra'><div>"
    "On Mon, Jan 5, 2026 10:00 AM, Alice Example "
    "&lt;<a href='mailto:alice@example.com'>alice@example.com</a>&gt; wrote:<br/>"
    "<blockquote class='gmail_quote'>"
    "<div>Previous message: the report will follow soon.</div><br>"
    "<div class='gmail_quote'>2026年1月4日(日) 9:00 &lt;bob@example.com&gt;:"
    "<blockquote class='gmail_quote'><div>Oldest message from Bob.</div></blockquote>"
    "</div>"
    "</blockquote>"
    "</div></div>"
)


def test_gmail_extra_keeps_new_reply_as_latest_turn():
    turns = parse_thread(HTML, None)

    assert turns is not None
    top = turns[0]
    assert top["level"] == 0
    assert "Newest reply: the report is attached." in top["body_html"]
    # Words like "on" inside the reply must not be mistaken for the start
    # of an "On <date> ... wrote:" attribution and stripped.
    assert "Visits on request are fine." in top["body_html"]
    assert "Item one on the list." in top["body_html"]
    assert "Thanks," in top["body_html"]
    # The attribution line belongs to the quote, not the new reply.
    assert "wrote:" not in top["body_html"]
    assert "Previous message" not in top["body_html"]

    quoted = [t for t in turns if t["level"] >= 1]
    assert quoted, turns
    assert "Previous message" in quoted[0]["body_html"]
    assert "Newest reply" not in quoted[0]["body_html"]


def test_attribution_only_head_is_not_emitted_as_a_turn():
    turns = parse_thread(HTML, None)
    assert turns is not None
    level0 = [t for t in turns if t["level"] == 0]
    assert len(level0) == 1
    assert "Newest reply" in level0[0]["body_html"]
