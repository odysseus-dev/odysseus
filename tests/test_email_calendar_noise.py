import email
from pathlib import Path

from routes.email_pollers import _calendar_extraction_noise_reason


_REPO = Path(__file__).resolve().parent.parent
_POLLERS = _REPO / "routes" / "email" / "email_pollers.py"


def _msg(raw: str):
    return email.message_from_string(raw)


def test_marketing_blast_without_event_intent_is_skipped():
    msg = _msg(
        "From: Shop <deals@shop.example>\n"
        "Subject: 48-hour sale ends Friday\n"
        "List-Unsubscribe: <https://shop.example/unsub>\n\n"
        "Save 30% on everything. Shop now before this offer ends.\n"
    )
    assert _calendar_extraction_noise_reason(
        msg, "Save 30% on everything. Shop now before this offer ends.",
        "48-hour sale ends Friday", "deals@shop.example",
    ) == "bulk/list mail without event intent"


def test_spam_header_is_skipped_even_with_event_words():
    msg = _msg(
        "From: Someone <x@example.com>\n"
        "Subject: Meeting invitation\n"
        "X-Spam-Flag: YES\n\n"
        "Join the meeting at 3pm.\n"
    )
    assert _calendar_extraction_noise_reason(
        msg, "Join the meeting at 3pm.", "Meeting invitation", "x@example.com",
    ) == "spam header"


def test_real_booking_mail_with_bulk_headers_still_extracts():
    original = _msg(
        "From: Airline <no-reply@airline.example>\n"
        "Subject: Your flight NH 204 is confirmed\n"
        "List-Unsubscribe: <https://airline.example/unsub>\n\n"
        "Your flight NH 204 departs at 09:30. Check-in opens 24 hours before.\n"
    )
    hotel = _msg(
        "From: Hotel <booking@hotel.example>\n"
        "Subject: Your reservation is confirmed\n"
        "List-Unsubscribe: <https://hotel.example/unsub>\n\n"
        "Reservation code ABC123. Check-in from 15:00.\n"
    )
    assert _calendar_extraction_noise_reason(
        original, "Your flight NH 204 departs at 09:30.", "Your flight NH 204 is confirmed",
        "no-reply@airline.example",
    ) == ""
    assert _calendar_extraction_noise_reason(
        hotel, "Reservation code ABC123. Check-in from 15:00.", "Your reservation is confirmed",
        "booking@hotel.example",
    ) == ""


def test_commercial_mail_mentioning_event_without_booking_intent_is_skipped():
    msg = _msg(
        "From: Brand <news@brand.example>\n"
        "Subject: Exclusive offer for our community event\n\n"
        "Limited time offer. Join our event and save 20%.\n"
    )
    assert _calendar_extraction_noise_reason(
        msg, "Limited time offer. Join our event and save 20%.",
        "Exclusive offer for our community event", "news@brand.example",
    ) == "commercial mail without event intent"


def test_structured_calendar_attachment_bypasses_marketing_heuristics():
    msg = _msg(
        "From: Shop <deals@shop.example>\n"
        "Subject: Exclusive offer\n"
        "List-Unsubscribe: <https://shop.example/unsub>\n\n"
        "Limited time offer.\n"
    )
    assert _calendar_extraction_noise_reason(
        msg, "Limited time offer.", "Exclusive offer", "deals@shop.example",
        has_calendar_attachment=True,
    ) == ""


def test_calendar_extraction_applies_the_noise_guard():
    source = _POLLERS.read_text(encoding="utf-8")
    assert "_calendar_extraction_noise_reason(" in source
    assert "if _cal_noise_reason:" in source
    assert "need_cal = False" in source
