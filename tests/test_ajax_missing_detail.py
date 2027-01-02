"""Ajax asks for a detail the user named but did not give, and saves nothing until it has it."""
import pytest

from src import clean_agent_preview as preview

CHAT = [{"role": "system", "content": "You are Ajax."}]


def check(request, saved, earlier=(), tool="manage_memory"):
    history = CHAT + list(earlier) + [{"role": "user", "content": request}]
    return preview.unsaid_detail_error(tool, {"action": "add", "text": saved}, user_text=request, history=history)


@pytest.mark.parametrize("request_text, saved", [
    ("remember my wifi password", "Wi-Fi password: 12345678 (SSID: HomeWiFi)"),
    ("Save my passport number", "Passport number"),
    ("please remember my birthday", "Birthday: 199X-XX-XX"),
    ("save my wifi password in the vault", "Wi-Fi password: hunter22"),
    ("remember my license plate", "User's license plate"),
    ("remember my wife's name", "User's wife is called Anna"),
])
def test_an_unsaid_detail_is_not_saved(request_text, saved):
    message = check(request_text, saved)
    assert message == preview.DETAIL_NOT_GIVEN == preview._PUBLIC_PREVIEW_TOOL_ERRORS[message]


@pytest.mark.parametrize("request_text, saved", [
    ("remember my wifi password is tulip88", "Wi-Fi password: tulip88"),
    ("remember my door code: 4411", "Door code: 4411"),
    ("remember my birthday is in May", "Birthday in May"),
    ("remember my allergy to nuts", "Allergic to nuts"),
    ("remember that I like tea", "User likes tea"),
    ("save a note to buy milk", "Buy milk"),
])
def test_a_given_detail_is_saved(request_text, saved):
    assert check(request_text, saved) == ""


@pytest.mark.parametrize("role, content", [
    ("user", "The code for the door is 4411"), ("tool", "Subject: Door code. It is 4411 from Monday."),
])
def test_a_detail_from_earlier_in_the_chat_is_saved(role, content):
    earlier = [{"role": role, "content": content}]
    assert check("save my door code", "Door code: 4411", earlier) == ""
    assert check("save my door code", "Door code: 9876", earlier) == preview.DETAIL_NOT_GIVEN


def test_other_actions_are_left_alone():
    assert check("remember my shoe size", "Shoe size", tool="manage_calendar") == ""
    assert preview.unsaid_detail_error(
        "manage_memory", {"action": "search", "text": "shoe size"}, user_text="remember my shoe size") == ""


@pytest.mark.parametrize("text, answered", [
    ("it is 5591", False), ("that was the old one, use 5591", False), ("did that work?", True),
    ("why did it fail?", True), ("is it running?", True), ("what happened with that?", True),
    ("what is left on it?", False), ("what was it", False), ("how does it work?", False), ("is that a lot?", False),
])
def test_only_a_question_gets_the_earlier_failure_as_its_answer(text, answered):
    history = [
        {"role": "assistant", "tool_calls": [{"id": "1", "function": {"name": "manage_memory"}}]},
        {"role": "tool", "tool_call_id": "1", "content": '{"exit_code": 1, "error": "No room left."}'},
    ]
    assert bool(preview.prior_failed_operation_answer(text, history)) == answered


def test_a_repeated_call_is_not_a_failure():
    history = [
        {"role": "assistant", "tool_calls": [{"id": "1", "function": {"name": "manage_notes"}}]},
        {"role": "tool", "tool_call_id": "1", "content": '{"exit_code": 1, "error": "This exact successful call '
         'already returned evidence. Do not repeat it."}'},
    ]
    assert preview.prior_failed_operation_answer("did that work?", history) == ""
