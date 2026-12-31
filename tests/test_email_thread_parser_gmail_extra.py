"""Gmail replies sent from some clients put the new reply in a top-level
<div> and the quoted history in a sibling div.gmail_extra, where the
"On <date>, <sender> wrote:<br>" attribution sits next to the blockquote.

The parser used to look only at the blockquote's immediate parent for the
new reply, found just the attribution line there, and dropped the real new
message, so the reader showed the previous email as the latest one.
"""
import pytest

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


EN_ATTRIBUTION = "On Mon, Jan 5, 2026 10:00 AM, Alice &lt;alice@example.com&gt; wrote:"
JP_ATTRIBUTION = "2026年1月4日(日) 9:00 &lt;bob@example.com&gt;:"


@pytest.mark.parametrize(
    "head",
    [
        f"<div>On balance yes.</div><p>Keep me</p><div>{EN_ATTRIBUTION}</div>",
        f"<div>2026/1/3 10:00 is fine.</div><p>Keep me</p><div>{JP_ATTRIBUTION}</div>",
        f"2026/1/3 10:00 is fine.<br>Keep me<br>{JP_ATTRIBUTION}",
    ],
)
def test_reply_that_starts_like_an_attribution_is_kept(head):
    turns = parse_thread(f"{head}<blockquote>Old text</blockquote>", None)

    assert turns is not None
    assert turns[0]["level"] == 0
    assert "Keep me" in turns[0]["body_html"]
    assert "Old text" not in turns[0]["body_html"]
    assert turns[1]["body_html"] == "Old text"


def _gmail_extra(reply, attribution):
    return (
        f"<div>{reply}</div><div class='gmail_extra'>{attribution}<br>"
        "<blockquote>Previous<blockquote>Oldest</blockquote></blockquote></div>"
    )


@pytest.mark.parametrize(
    "attribution",
    [
        EN_ATTRIBUTION,
        JP_ATTRIBUTION,
        "El lunes Ana escribió:",
        "Le lun. 5 janv. 2026 à 10:00, Ana &lt;ana@example.com&gt; a écrit :",
        "Am 5.1.2026 um 10:00 schrieb Ana:",
        "张三 写道：",
    ],
)
def test_wrapped_attribution_moves_from_the_reply_to_the_quote(attribution):
    turns = parse_thread(_gmail_extra("NEW", attribution), None)

    assert [t["level"] for t in turns] == [0, 1, 2]
    assert turns[0]["body_html"] == '<div>NEW</div><div class="gmail_extra"><br/></div>'
    assert turns[1]["body_html"] == "Previous"
    assert turns[1]["meta"]


@pytest.mark.parametrize(
    "reply",
    ["On Tuesday I approved what Alice wrote:", "On Friday, Alice wrote:", EN_ATTRIBUTION],
)
def test_reply_that_ends_like_an_attribution_is_kept(reply):
    turns = parse_thread(_gmail_extra(reply, EN_ATTRIBUTION), None)

    assert [t["level"] for t in turns] == [0, 1, 2]
    assert turns[0]["body_html"].startswith(f"<div>{reply}</div>")


def test_preformatted_reply_keeps_every_line_before_the_attribution():
    html = (
        f"<pre>2026/1/3 10:00 is fine.\nKeep me\n{JP_ATTRIBUTION}</pre>"
        "<blockquote>Old text</blockquote>"
    )
    turns = parse_thread(html, None)

    assert [t["level"] for t in turns] == [0, 1]
    assert turns[0]["body_html"] == "<pre>2026/1/3 10:00 is fine.\nKeep me\n</pre>"


def test_bottom_posted_reply_drops_the_attribution_above_the_quote():
    html = f"{EN_ATTRIBUTION}<br><blockquote>Old text</blockquote><div>Reply</div>"
    turns = parse_thread(html, None)

    assert [t["body_html"] for t in turns] == ["<div>Reply</div>", "Old text"]


def test_attribution_search_stops_at_the_line_before_the_quote(monkeypatch):
    """A long reply must not be scanned: the old pattern went quadratic."""
    from src import email_thread_parser

    seen = []
    original = email_thread_parser._is_attribution_line
    monkeypatch.setattr(
        email_thread_parser,
        "_is_attribution_line",
        lambda line, wrapped: seen.append(line) or original(line, wrapped),
    )
    long_reply = "On balance yes. " * 6000
    quote = "<blockquote>Old text</blockquote>"

    assert "On balance yes." in parse_thread(long_reply + quote, None)[0]["body_html"]
    assert seen == []
    parse_thread(f"<p>{long_reply}</p><p>Last line</p>{quote}", None)
    assert seen == ["Last line"]


GMAIL_QUOTE = "<blockquote class='gmail_quote'>Previous</blockquote>"
SIGNATURE = "<div class='gmail_signature'>Bob Sig</div>"
SPLIT_ATTRIBUTION = EN_ATTRIBUTION.replace("AM, ", "AM,<br>")
WRAPPED_QUOTE = f"<div class='gmail_quote'>{EN_ATTRIBUTION}<br>{GMAIL_QUOTE}</div>"


@pytest.mark.parametrize(
    ("wrapper", "also_kept"),
    [
        pytest.param(f"{EN_ATTRIBUTION}<br>{GMAIL_QUOTE}{SIGNATURE}", "Bob Sig", id="signature"),
        pytest.param(f"{SPLIT_ATTRIBUTION}<br>{GMAIL_QUOTE}", "", id="split-attribution"),
        pytest.param(f"{WRAPPED_QUOTE}{SIGNATURE}", "Bob Sig", id="signature-after-gmail-quote"),
        pytest.param(f"{SIGNATURE}{WRAPPED_QUOTE}", "Bob Sig", id="signature-before-gmail-quote"),
    ],
)
def test_reply_is_kept_when_the_wrapper_holds_more_than_the_quote(wrapper, also_kept):
    turns = parse_thread(f"<div>NEW</div><div class='gmail_extra'>{wrapper}</div>", None)

    assert [t["level"] for t in turns] == [0, 1]
    assert turns[0]["body_html"].startswith("<div>NEW</div>")
    assert also_kept in turns[0]["body_html"]
    assert "Previous" not in turns[0]["body_html"]
    assert turns[1]["body_html"] == "Previous"
    assert "alice@example.com" in turns[1]["meta"]


@pytest.mark.parametrize(
    "own_attribution",
    [
        f"<div class='gmail_attr'>{EN_ATTRIBUTION}<br></div>",
        f"{EN_ATTRIBUTION}<br>",
        f"{SPLIT_ATTRIBUTION}<br>",
    ],
    ids=["gmail-attr", "older-gmail", "older-gmail-split"],
)
def test_line_before_a_quote_with_its_own_attribution_stays_in_the_reply(own_attribution):
    html = (
        "<div>NEW</div><div>On Jan 5, Carol wrote:</div><br>"
        f"<div class='gmail_quote'>{own_attribution}{GMAIL_QUOTE}</div>"
    )
    turns = parse_thread(html, None)

    assert "NEW" in turns[0]["body_html"]
    assert "On Jan 5, Carol wrote:" in turns[0]["body_html"]
    assert not any("Carol" in (t["meta"] or "") for t in turns)
    assert any("alice@example.com" in (t["meta"] or "") for t in turns)


def test_quoted_message_that_starts_with_an_attribution_keeps_its_sender():
    """A bottom-posted message opens with a quote of its own."""
    html = (
        f"<div>NEW</div><div>{EN_ATTRIBUTION}</div>"
        f"<blockquote>{JP_ATTRIBUTION}<br><blockquote>Oldest</blockquote>Previous</blockquote>"
    )
    turns = parse_thread(html, None)

    assert turns[0]["body_html"] == "<div>NEW</div>"
    assert "alice@example.com" in turns[1]["meta"]


def test_style_outside_the_wrapper_is_not_taken_for_a_reply():
    html = (
        "<style>p{color:red}</style>"
        f"<div><p>NEW</p><div>{EN_ATTRIBUTION}</div>{GMAIL_QUOTE}</div>"
    )
    turns = parse_thread(html, None)

    assert turns[0]["body_html"] == "<p>NEW</p>"
