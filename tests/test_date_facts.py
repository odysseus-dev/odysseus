"""Dates in a message are counted for the model."""
from datetime import date

import pytest

from src import clean_agent_preview as preview
from src.date_facts import date_facts

TODAY = date(2027, 1, 2)  # a Saturday


@pytest.mark.parametrize("text, fact", [
    ("what day is it in 10 days?", "in 10 days = Tuesday 2027-01-12 (10 days from today)"),
    ("three weeks from now", "three weeks from now = Saturday 2027-01-23 (21 days from today)"),
    ("what was the date 5 days ago", "5 days ago = Monday 2026-12-28 (5 days ago)"),
    ("in a month", "in a month = Tuesday 2027-02-02 (31 days from today)"),
    ("what weekday is the 5th of June 2027", "5th of June 2027 = Saturday 2027-06-05 (154 days from today)"),
    ("is 2024-02-29 a Thursday?", "2024-02-29 = Thursday 2024-02-29 (1038 days ago)"),
    ("is it January 2?", "January 2 = Saturday 2027-01-02 (today)"),
])
def test_dates_are_counted(text, fact):
    assert date_facts(text, TODAY) == fact


@pytest.mark.parametrize("text, fact", [
    ("what did I do on December 20?",
     "December 20 = Sunday 2026-12-20 (13 days ago) or Monday 2027-12-20 (352 days from today)"),
    ("how long till christmas",
     "christmas = Friday 2026-12-25 (8 days ago) or Saturday 2027-12-25 (357 days from today)"),
    ("days until Feb 29", "Feb 29 = Thursday 2024-02-29 (1038 days ago) or Tuesday 2028-02-29 (423 days from today)"),
])
def test_a_date_without_a_year_can_be_past_or_future(text, fact):
    assert date_facts(text, TODAY) == fact


@pytest.mark.parametrize("text", [
    "", "buy 3 apples", "remind me tomorrow", "2027-13-45", "February 31", "in 9999 years",
    "the meeting is at 10:30", "version 1.0.9",
])
def test_other_text_is_left_alone(text):
    assert date_facts(text, TODAY) == ""


@pytest.mark.parametrize("text, fact", [
    ("dentist Monday 9:00", "the coming Monday = Monday 2027-01-04 (2 days from today)"),
    ("gym every wednesday", "the coming Wednesday = Wednesday 2027-01-06 (4 days from today)"),
    ("lunch next Friday", "Friday next week = Friday 2027-01-08 (6 days from today)"),
    ("Sunday brunch next week", "Sunday next week = Sunday 2027-01-10 (8 days from today)"),
    ("what did I do last Friday", "last Friday = Friday 2027-01-01 (1 day ago)"),
    ("Thursday last week", "Thursday last week = Thursday 2026-12-24 (9 days ago)"),
    ("lunch on Saturday",
     "the coming Saturday = Saturday 2027-01-02 (today) or Saturday 2027-01-09 (7 days from today)"),
    ("Friday, 2027-01-15", "2027-01-15 = Friday 2027-01-15 (13 days from today)"),
    ("Monday the 11th", ""),
])
def test_a_weekday_gets_its_date(text, fact):
    assert date_facts(text, TODAY) == fact


def test_every_weekday_in_a_list_is_counted():
    facts = date_facts("Monday gym, Tuesday call, Wednesday gym, Thursday lunch, Friday haircut, Sunday brunch", TODAY)
    assert facts.count("the coming") == 6


@pytest.mark.parametrize("text, monday", [
    ("put everything from that note in my calendar", "the coming Monday = Monday 2027-01-04"),
    ("put that note in my calendar for next week", "Monday next week = Monday 2027-01-04"),
])
def test_plans_get_the_week_as_the_days_may_stand_in_a_note(text, monday):
    facts = date_facts(text, TODAY)
    assert monday in facts and facts.count(" = ") == 7


def test_a_time_is_not_a_day_of_the_month():
    assert date_facts("15 January 9:00 dentist", TODAY).startswith("15 January = ")


def test_the_end_of_a_month_stays_in_the_next_month():
    assert "2027-02-28" in date_facts("in one month", date(2027, 1, 31))


def test_the_model_reads_them_beside_the_clock(monkeypatch):
    from datetime import datetime, timezone

    monkeypatch.setattr("src.user_time.now_user_local", lambda *_: datetime(2027, 1, 2, 9, tzinfo=timezone.utc))
    history = [{"role": "user", "content": "what day is it in 10 days?"}]
    preview.add_clock(history)
    assert "in 10 days = Tuesday 2027-01-12" in history[0]["content"]
    assert history[1]["content"] == "what day is it in 10 days?"


@pytest.mark.parametrize("text", [
    "in fıve days",
    "aprıl 5",
    "chrıstmas",
    "in ſix days",
    "frıday meeting",
    "İn 5 days",
])
def test_unicode_case_folding_never_crashes(text):
    assert date_facts(text, TODAY) == ""


@pytest.mark.parametrize("text", [
    "10,000 years ago",
    "1.5 years ago",
    "1/2 year ago",
    "twenty-two days ago",
    "2-3 days ago",
    "2–3 days ago",
    "10:05 days ago",
    "after 3 days of rain, I stayed home",
    "If my flight lands on March 5, what date is it after 10 days?",
    "in 2 days from March 5",
    "I learned so much in 2 years of college",
    "in 2 days after March 5",
])
def test_span_boundaries_and_anchors_do_not_fabricate_wrong_dates(text):
    facts = date_facts(text, TODAY)
    for bad in (
        "000 years ago = ",
        "5 years ago = ",
        "2 year ago = ",
        "two days ago = ",
        "3 days ago = ",
        "05 days ago = ",
        "after 3 days = ",
        "after 10 days = ",
        "in 2 days = ",
        "in 2 years = ",
    ):
        assert bad not in facts


@pytest.mark.parametrize("text, expected", [
    ("in 2 days at noon", "in 2 days = Monday 2027-01-04 (2 days from today)"),
    ("remind me in 2 weeks about rent", "in 2 weeks = Saturday 2027-01-16 (14 days from today)"),
    ("in 2 days and 3 hours", "in 2 days = Monday 2027-01-04 (2 days from today)"),
    ("in 2 days a package arrives", "in 2 days = Monday 2027-01-04 (2 days from today)"),
])
def test_future_spans_followed_by_a_words_are_not_dropped(text, expected):
    assert expected in date_facts(text, TODAY)


def test_explicit_years_holidays_ranges_overlaps_newlines_and_truncation():
    assert date_facts("Christmas 2025", TODAY) == "Christmas 2025 = Thursday 2025-12-25 (373 days ago)"
    assert date_facts("FY starts October 1, 2025-26", TODAY) == "October 1, 2025 = Wednesday 2025-10-01 (458 days ago)"
    assert date_facts("Christmas 2025-12-25", TODAY) == "2025-12-25 = Thursday 2025-12-25 (373 days ago)"
    assert date_facts("5 June 2025-06-07", TODAY) == "2025-06-07 = Saturday 2025-06-07 (574 days ago)"
    assert date_facts("October 1, 1776-07-04", TODAY) == ""
    assert date_facts("Valentine's Day 2025", TODAY) == "Valentine's Day 2025 = Friday 2025-02-14 (687 days ago)"
    assert date_facts("New Year's Day 2025", TODAY) == "New Year's Day 2025 = Wednesday 2025-01-01 (731 days ago)"
    assert date_facts("January 2, 1776", TODAY).startswith("January 2, 1776 = Tuesday 1776-01-02 (")
    assert date_facts("May 3,2027", TODAY) == "May 3,2027 = Monday 2027-05-03 (121 days from today)"
    assert date_facts("June 5-7, 2025", TODAY) == ""
    assert date_facts("June 5–7, 2025", TODAY) == ""
    assert date_facts("June 5 - 7, 2025", TODAY) == ""
    assert date_facts("5–7 June 2025", TODAY) == ""
    assert date_facts("call at 10:15 May be late", TODAY) == ""
    assert "0830" not in date_facts("Flight on 5 June 0830", TODAY)
    assert "1500" not in date_facts("On May 5 1500 people attended", TODAY)
    assert "1000" not in date_facts("Buy a Halloween 1000 piece puzzle", TODAY)
    assert date_facts("5 June 20:00", TODAY) == "5 June = Friday 2026-06-05 (211 days ago) or Saturday 2027-06-05 (154 days from today)"
    assert date_facts("5 June\n20:00", TODAY) == "5 June = Friday 2026-06-05 (211 days ago) or Saturday 2027-06-05 (154 days from today)"
    assert "Feb 2" not in date_facts("14 Feb 2 days from now", TODAY)
    assert "14 Feb = " in date_facts("14 Feb 2 days from now", TODAY)
    assert "2 days from now = " in date_facts("14 Feb 2 days from now", TODAY)
    assert date_facts("May 12:30 work for you?", TODAY) == ""

    # Truncation boundary safety: whitespace-only prefix never crashes, and
    # truncated tail tokens never fabricate sliced/inverted dates or drop years.
    assert date_facts(" " * 2000 + "hello", TODAY) == ""
    assert date_facts(("a " * 995) + "December 25", TODAY) == ""
    assert date_facts(("a " * 995) + "aa May 3 1999", TODAY) == ""
    assert date_facts(("a " * 994) + "in 2 days ago", TODAY) == ""
    assert date_facts(("a " * 995) + "a Monday the 11th", TODAY) == ""
    assert "in 10 days = Tuesday 2027-01-12" in date_facts("what day is it in 10 days? " + ("a " * 1000), TODAY)


def test_add_clock_ignores_attachment_paths_and_handles_multimodal_list(monkeypatch):
    from datetime import datetime, timezone

    monkeypatch.setattr("src.user_time.now_user_local", lambda *_: datetime(2027, 1, 2, 9, tzinfo=timezone.utc))

    # Attachment filename with ISO date must not leak into clock context.
    attached_history = [{"role": "user", "content": "summarize this file"}]
    preview.add_uploaded_file_paths(
        attached_history,
        [{"name": "invoice-2026-11-01.pdf", "path": "/tmp/invoice-2026-11-01.pdf"}],
    )
    preview.add_clock(attached_history)
    assert "2026-11-01" not in attached_history[0]["content"]

    # Flattened string containing Uploaded image reference must not leak dates.
    flattened_history = [{
        "role": "user",
        "content": "describe this\nUploaded image reference: odysseus://attachment/2026-11-01",
    }]
    preview.add_clock(flattened_history)
    assert "2026-11-01" not in flattened_history[0]["content"]

    # Explicit user_text override is still sanitized by _clock_user_text.
    override_history = [{"role": "user", "content": "hello"}]
    preview.add_clock(
        override_history,
        user_text="hello\nUploaded image reference: odysseus://attachment/2026-11-01",
    )
    assert "2026-11-01" not in override_history[0]["content"]

    # Multimodal list message text blocks should still receive date facts.
    multimodal_history = [{
        "role": "user",
        "content": [
            {"type": "text", "text": "what day is it in 10 days?"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
            {"type": "text", "text": "Uploaded image reference: odysseus://attachment/2026-11-01"},
        ],
    }]
    preview.add_clock(multimodal_history)
    assert "in 10 days = Tuesday 2027-01-12" in multimodal_history[0]["content"]
    assert "2026-11-01" not in multimodal_history[0]["content"]


def test_named_day_and_add_clock_preserve_timezone_facts(monkeypatch):
    from datetime import datetime, timezone
    from src.date_facts import named_day

    assert named_day("tomorrow at 9am", TODAY) == date(2027, 1, 3)
    assert named_day("day after tomorrow", TODAY) == date(2027, 1, 4)
    assert named_day("yesterday", TODAY) == date(2027, 1, 1)
    assert named_day("lunch on Saturday", TODAY) == date(2027, 1, 9)
    assert named_day("15:30 UTC on 2 August 2027", TODAY) == date(2027, 8, 2)
    assert named_day("Christmas 2025", TODAY) == date(2025, 12, 25)
    assert named_day(" " * 2000 + "tomorrow", TODAY) is None
    assert "in 10 days = Tuesday 2027-01-12" in date_facts("in 10 days" + " " * 2000, TODAY)
    assert "in 10 days = Tuesday 2027-01-12" in date_facts("what day is it in 10 days? " + "a" * 2000, TODAY)

    monkeypatch.setattr("src.user_time.now_user_local", lambda *_: datetime(2027, 1, 2, 9, tzinfo=timezone.utc))
    multimodal_tz_history = [{
        "role": "user",
        "content": [
            {"type": "text", "text": "what time is it in New York when it is 9am here tomorrow?"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
            {"type": "text", "text": "Uploaded image reference: odysseus://attachment/2026-11-01"},
        ],
    }]
    preview.add_clock(multimodal_tz_history)
    assert "on Sunday 2027-01-03" in multimodal_tz_history[0]["content"]
    assert "in New York" in multimodal_tz_history[0]["content"]
    assert "2026-11-01" not in multimodal_tz_history[0]["content"]
