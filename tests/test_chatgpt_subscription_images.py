"""Images reach a ChatGPT Subscription model as images."""
import pytest

from src.chatgpt_subscription import build_responses_input
from src.llm_core import _build_chatgpt_responses_payload

PNG = "data:image/png;base64,iVBORw0KGgo="


@pytest.mark.parametrize("image", [
    {"type": "image_url", "image_url": {"url": PNG}},
    {"type": "input_image", "image_url": PNG},
])
def test_an_image_is_sent_next_to_the_question(image):
    message = {"role": "user", "content": [{"type": "text", "text": "What is this?"}, image]}

    assert build_responses_input([message]) == [{"role": "user", "content": [
        {"type": "input_text", "text": "What is this?"},
        {"type": "input_image", "image_url": PNG},
    ]}]


def test_an_image_without_text_has_no_empty_text():
    [item] = build_responses_input([{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": PNG}}]}])
    assert item["content"] == [{"type": "input_image", "image_url": PNG}]


@pytest.mark.parametrize("content, text", [
    ("Hello", "Hello"), (None, ""), ([], ""),
    ([{"type": "text", "text": "one"}, "stray", {"type": "text", "text": "two"}], "one\ntwo"),
    ([{"type": "image_url", "image_url": {}}], ""),
])
def test_text_is_unchanged(content, text):
    [item] = build_responses_input([{"role": "user", "content": content}])
    assert item == {"role": "user", "content": [{"type": "input_text", "text": text}]}


def test_an_assistant_message_only_holds_text():
    [item] = build_responses_input([{"role": "assistant", "content": [
        {"type": "text", "text": "Here it is."}, {"type": "image_url", "image_url": {"url": PNG}}]}])
    assert item["content"] == [{"type": "output_text", "text": "Here it is."}]


def test_the_image_is_part_of_the_request():
    payload = _build_chatgpt_responses_payload("gpt-6-luna", [{"role": "system", "content": "Be brief."}, {
        "role": "user", "content": [{"type": "image_url", "image_url": {"url": PNG}}]}], 1.0, 100)
    assert payload["input"][0]["content"] == [{"type": "input_image", "image_url": PNG}]
