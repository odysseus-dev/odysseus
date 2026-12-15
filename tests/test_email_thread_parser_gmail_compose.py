from src.email_thread_parser import parse_thread


def test_gmail_compose_wrappers_without_quote_header_render_flat():
    html = (
        '<div dir="ltr">'
        '<div class="gmail_quote"><div class="gmail_attr"><span>Dear Alex</span></div></div>'
        '<div class="gmail_quote"><font><br></font></div>'
        '<div class="gmail_quote"><div>Please find the attached report for approval.</div>'
        '<div>Regards,<br>Sam</div></div>'
        '</div>'
    )
    assert parse_thread(html, None) is None
