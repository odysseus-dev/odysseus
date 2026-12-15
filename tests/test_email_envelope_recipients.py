"""Regression: SMTP envelope recipients must be parsed, not split on bare commas.

The send paths built the RCPT TO list with `field.split(",")`, which corrupts a
display name containing a comma (e.g. `"Smith, John" <john@example.com>`, the common
Outlook / corporate address-book form): it splits into `"Smith` and
`John" <john@example.com>`, so the broken fragments are handed to smtp.sendmail and
delivery fails. `_envelope_recipients` uses email.utils.getaddresses instead.
"""
import routes.email_routes as email_routes


def test_display_name_with_comma_yields_one_address():
    assert email_routes._envelope_recipients('"Smith, John" <john@example.com>') == ["john@example.com"]


def test_multiple_plain_addresses():
    assert email_routes._envelope_recipients("a@example.com, b@example.com") == ["a@example.com", "b@example.com"]


def test_to_cc_bcc_combined_and_none_safe():
    got = email_routes._envelope_recipients('"Doe, Jane" <jane@example.com>, bob@example.com', None, "carol@example.com")
    assert got == ["jane@example.com", "bob@example.com", "carol@example.com"]


def test_empty_and_none_fields():
    assert email_routes._envelope_recipients("", None) == []


def test_trailing_dot_in_recipient_is_removed_before_headers_and_envelope():
    assert email_routes._normalize_addr_field("office@example.com.") == "office@example.com"
    assert email_routes._normalize_addr_field("Name <office@example.com.>") == "Name <office@example.com>"
    got = email_routes._envelope_recipients("office@example.com.")
    assert got == ["office@example.com"]


def test_quoted_name_with_comma_survives_normalization():
    assert email_routes._normalize_addr_field('"Smith, John" <john@example.com>, jane@example.com.') == (
        '"Smith, John" <john@example.com>, jane@example.com'
    )
