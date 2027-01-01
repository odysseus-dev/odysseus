"""What a reader of an answer stream ends up with."""


def shown_answer(events):
    """The answer after all events. A final response replaces the text before it."""
    text = ""
    for event in events:
        if event.get("type") == "final_response":
            text = event["content"]
        elif "delta" in event and event.get("thinking") is not True:
            text += event["delta"]
    return text
