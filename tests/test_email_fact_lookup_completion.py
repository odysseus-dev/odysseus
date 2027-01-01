from email import message_from_string

from mcp_servers.email_server import _extract_text as mcp_extract_text
from routes.email_helpers import _extract_text as route_extract_text


def test_nonmultipart_html_email_is_plain_text_at_both_boundaries():
    message = message_from_string(
        "Content-Type: text/html; charset=utf-8\n\n"
        "<html><body><div>Property address:</div>"
        "<div><b>598-7 Nagakura</b>, Karuizawa</div></body></html>"
    )

    for extract in (mcp_extract_text, route_extract_text):
        body = extract(message)
        assert "Property address:" in body
        assert "598-7 Nagakura" in body
        assert "<div>" not in body










def test_read_email_tool_header_is_clickable_live_and_after_refresh():
    # The live view and a reloaded chat both use the renderer's function.
    source = open("static/js/chatRenderer.js", encoding="utf-8").read()
    assert "'Open this email'" in source
    assert "_toolHeaderHashLinkHtml(" in source
