"""Each request must start with the previous one, so model servers can reuse it (#4541, #4317)."""

from datetime import datetime, timedelta, timezone

import pytest

from src import user_time
from src.prompt_layout import retrieved_context_beside_latest_turn, with_time_context
from src.prompt_security import untrusted_context_message

START = datetime(2026, 6, 7, 9, 16, 30, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def utc_user():
    user_time.clear_user_time_context()
    user_time.set_user_tz_offset(0)
    yield
    user_time.clear_user_time_context()


def said(text, minutes=0):
    stamp = (START + timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")
    return {"role": "user", "content": text, "metadata": {"timestamp": stamp}}


def replied(text):
    return {"role": "assistant", "content": text}


def request(messages, minutes):
    laid_out = with_time_context(messages, START + timedelta(minutes=minutes, seconds=1))
    return [(m["role"], m["content"]) for m in laid_out]


def test_the_next_request_extends_the_previous_one():
    system = {"role": "system", "content": "You are Odysseus."}
    history = [system, said("one", 0)]
    previous = request(history, 0)

    for turn, minutes in enumerate((0, 3, 50, 60 * 15), start=2):
        history += [replied(f"reply {turn}"), said(f"message {turn}", minutes)]
        current = request(history, minutes)
        assert current[:len(previous)] == previous
        previous = current


def test_the_model_is_told_the_time_of_the_newest_message():
    history = [said("one", 0), replied("ok"), said("two", 44)]

    contents = [content for _, content in request(history, 44)]

    assert "Today is Sunday, June 7, 2026" in contents[0] and "9:16 AM" in contents[0]
    assert contents[-2:] == ["[Context: it is now 10:00 AM]", "two"]


def test_a_new_day_repeats_the_full_date():
    contents = [content for _, content in request([said("one", 0), replied("ok"), said("two", 60 * 24)], 60 * 24)]

    assert "Today is Monday, June 8, 2026" in contents[-2]


def test_messages_within_the_same_minute_share_one_time():
    assert len(request([said("one", 0), replied("ok"), said("two", 0)], 0)) == 4


def test_regenerating_an_old_message_uses_the_actual_time():
    contents = [content for _, content in request([said("what day is it?", 0)], 60 * 24)]

    assert "June 8, 2026" in contents[0] and "June 7" not in contents[0]


@pytest.mark.parametrize("stamp", [None, "", "yesterday", 5])
def test_a_missing_or_invalid_timestamp_still_gives_the_time(stamp):
    message = {"role": "user", "content": "hi", "metadata": {"timestamp": stamp}}

    assert "June 7, 2026" in request([message], 0)[0][1]


def test_a_caller_supplied_clock_is_not_repeated():
    clock = user_time.current_datetime_context_message_for_tz("Europe/Berlin", START)

    assert with_time_context([clock, said("run the task")]) == [clock, said("run the task")]


def test_time_context_is_never_taken_for_a_user_turn():
    from src.agent_runtime.route_request import is_direct_conversation_message

    laid_out = with_time_context([said("hi")], START)

    assert [is_direct_conversation_message(m) for m in laid_out] == [False, True]


def test_retrieved_context_sits_beside_the_message_it_was_retrieved_for():
    skills = untrusted_context_message("available skills index", "skills")
    memory = untrusted_context_message("saved memory: retrieved context", "likes tea")
    system = {"role": "system", "content": "You are Odysseus."}
    history = [said("one"), replied("ok")]

    laid_out = retrieved_context_beside_latest_turn([system, skills, memory, *history, said("two")])

    assert laid_out == [system, skills, *history, memory, said("two")]


def test_a_first_message_keeps_its_context_in_place():
    messages = [untrusted_context_message("retrieved documents", "text"), said("one")]

    assert retrieved_context_beside_latest_turn(messages) == messages


def test_inputs_are_not_modified():
    messages = [untrusted_context_message("retrieved documents", "t"), said("one"), replied("ok"), said("two")]
    before = [dict(m) for m in messages]

    with_time_context(retrieved_context_beside_latest_turn(messages), START)

    assert messages == before
