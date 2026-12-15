"""Outlook often puts an entire reply chain in one WordSection1 container and
marks each earlier message with a plain inline From/Sent block rather than a
blockquote or divRplyFwdMsg. The parser must split on those inline headers and
must not mistake the generic WordSection1 wrapper for a quoted message.
"""
from src.email_thread_parser import parse_thread


def _header(sender, address, sent, subject="Example subject"):
    return (
        "<div><p>"
        f"<b>From:</b> {sender} &lt;{address}&gt;<br>"
        f"<b>Sent:</b> {sent}<br>"
        "<b>To:</b> Bob &lt;bob@example.com&gt;<br>"
        f"<b>Subject:</b> {subject}"
        "</p></div>"
    )


def test_outlook_wordsection_inline_headers_split_each_message():
    html = (
        "<html><body><div class='WordSection1'>"
        "<p>Newest reply.</p>"
        + _header("Alice Example", "alice@example.com", "Friday, May 1, 2026 10:00 AM")
        + "<p>Earlier reply.</p>"
        + _header("Bob Example", "bob@example.com", "Thursday, April 30, 2026 9:00 AM")
        + "<p>Oldest reply.</p>"
        "</div></body></html>"
    )
    turns = parse_thread(html, None)
    assert turns is not None
    assert [t["level"] for t in turns] == [0, 1, 2]
    assert "Newest reply." in turns[0]["body_html"]
    assert turns[0]["meta"] is None
    assert "Earlier reply." in turns[1]["body_html"]
    assert "Alice Example" in turns[1]["meta"]
    assert "alice@example.com" in turns[1]["meta"]
    assert "Oldest reply." in turns[2]["body_html"]
    assert "Bob Example" in turns[2]["meta"]
    assert all("From:" not in t["body_html"] for t in turns)


def test_outlook_wordsection_without_reply_headers_is_not_a_quote():
    html = "<html><body><div class='WordSection1'><p>Only one message.</p></div></body></html>"
    assert parse_thread(html, "Only one message.") is None
