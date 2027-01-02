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


def test_the_end_of_a_month_stays_in_the_next_month():
    assert "2027-02-28" in date_facts("in one month", date(2027, 1, 31))


def test_the_model_reads_them_beside_the_clock(monkeypatch):
    from datetime import datetime, timezone

    monkeypatch.setattr("src.user_time.now_user_local", lambda *_: datetime(2027, 1, 2, 9, tzinfo=timezone.utc))
    history = [{"role": "user", "content": "what day is it in 10 days?"}]
    preview.add_clock(history)
    assert "in 10 days = Tuesday 2027-01-12" in history[0]["content"]
    assert history[1]["content"] == "what day is it in 10 days?"
