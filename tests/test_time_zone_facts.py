"""The time in another place is worked out for the model."""
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from src.time_zone_facts import time_zone_facts

NOW = datetime(2027, 1, 2, 13, 20, tzinfo=ZoneInfo("Asia/Tokyo"))


@pytest.mark.parametrize("text, facts", [
    ("If a call is at 15:30 UTC on 2 August 2027, what time is that in Cairo and Madrid?",
     ["15:30 in UTC on Monday 2027-08-02", "18:30 on Monday 2027-08-02 in Cairo", "17:30 on Monday 2027-08-02 in Madrid",
      "00:30 on Tuesday 2027-08-03 where the user is"]),
    ("what time is it in New York when it is 9am here tomorrow?",
     ["09:00 where the user is on Sunday 2027-01-03 = 19:00 on Saturday 2027-01-02 in New York"]),
    ("if it's 3pm in Tokyo what time is it in LA",
     ["15:00 in Tokyo on Saturday 2027-01-02 = 22:00 on Friday 2027-01-01 in LA"]),
    ("what time is 9 pm EST for me", ["21:00 in EST", "= 11:00 on Sunday 2027-01-03 where the user is"]),
    ("the call is at noon london time", ["12:00 in London", "= 21:00 on Saturday 2027-01-02 where the user is"]),
    ("what time is it in london", ["in London it is now 04:20 on Saturday 2027-01-02 (UTC+0)"]),
    ("local time in india", ["09:50", "(UTC+5:30)"]),
    ("at what time is the eclipse of 2 August 2027 in Egypt", ["UTC+3 on 2027-08-02"]),
])
def test_the_time_elsewhere(text, facts):
    line = time_zone_facts(text, NOW)
    assert all(fact in line for fact in facts), line


@pytest.mark.parametrize("text", [
    "", "weather in Paris", "put dentist at 9:00 in my calendar", "what is the time",
    "book dinner in Rome at 8pm on Friday", "put dinner at 8pm in Rome in my calendar", "meeting with the Berlin office Monday 10am", "et 10:30 pt",
    "remind me in an hour to call Victoria", "version 10:20:30 in Paris",
])
def test_nothing_is_said_when_no_other_clock_is_asked_for(text):
    assert time_zone_facts(text, NOW) == ""


@pytest.mark.parametrize("text", ["what time is 25:00 in Paris", "what time is 13pm in Paris", "24:30 UTC"])
def test_an_impossible_time_is_not_converted(text):
    assert " = " not in time_zone_facts(text, NOW)


def test_the_model_reads_it_beside_the_clock(monkeypatch):
    from src import clean_agent_preview as preview

    monkeypatch.setattr("src.user_time.now_user_local", lambda *_: NOW)
    history = [{"role": "user", "content": "what time is it in London?"}]
    preview.add_clock(history)
    assert "in London it is now 04:20" in history[0]["content"]
