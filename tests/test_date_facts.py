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
