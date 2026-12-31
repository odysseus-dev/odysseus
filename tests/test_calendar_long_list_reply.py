import json

from src.clean_agent_preview import calendar_terminal_response


def test_a_clipped_calendar_result_is_still_shown_as_a_list():
    rows = "\n".join(
        f"- 2027-01-14T15:00:00 -> 2027-01-14T16:00:00: [Dentist visit {i}](#event-00000000-0000-0000-0000-{i:012d}) (Personal)"
        for i in range(90)
    )
    raw = json.dumps({"response": f"Found 90 event(s) between 2027-01-14 and 2027-01-14:\n{rows}"})
    clipped = raw[:8000] + "\n[Tool result truncated at 8000 characters.]"
    reply = calendar_terminal_response(clipped, user_text="What is in my calendar on January 14, 2027?")
    assert reply.startswith("I found 90 calendar events")
    assert "[Dentist visit 0]" in reply
    assert "truncated" not in reply and '{"response"' not in reply
