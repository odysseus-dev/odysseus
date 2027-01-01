"""An image that the model server refuses must not break the rest of the chat."""
import json

import pytest

from src import llm_core
from src.context_compactor import without_refused_images

GOOD = {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,GOOD"}}
BAD = {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,BAD"}}
NOTE = "[You cannot see this image. The model server did not accept it.]"
UNSEEN = {"role": "assistant", "content": NOTE[1:-1].replace("You cannot", "I could not")}
STOPPED = {"role": "assistant", "content": "[Agent stopped: Model request failed (HTTP 400)]"}


def user(text, *images):
    return {"role": "user", "content": [{"type": "text", "text": text}, *images] if images else text}


def answer(text):
    return {"role": "assistant", "content": text}


def images(messages):
    return [part["image_url"]["url"][-4:].strip(",") for m in messages if isinstance(m["content"], list)
            for part in m["content"] if part["type"] == "image_url"]


@pytest.fixture
def server(monkeypatch):
    """Refuses a request when ``refuses`` says so about its images, like a real server with one status and text."""
    state = {"seen": [], "refuses": lambda found: "BAD" in found, "status": 400, "says": "Failed to load image or audio file"}

    async def inner(_url, _model, messages, **_kwargs):
        state["seen"].append(messages)
        if state["refuses"](images(messages)):
            yield "event: error\ndata: " + json.dumps({"status": state["status"], "text": state["says"]}) + "\n\n"
            return
        yield 'data: {"delta": "ok"}\n\n'
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(llm_core, "_stream_llm_inner", inner)
    return state


async def ask(messages, **kwargs):
    return (await anext(llm_core.stream_llm("http://127.0.0.1:9/v1", "m", messages, **kwargs)))[:20]


@pytest.mark.parametrize("status, says", [
    (400, "Failed to load image or audio file"),                                         # Ollama
    (400, "Multimodal data provided, but model does not support multimodal requests."),  # Ollama, text only
    (500, "image input is not supported - hint: you may need to provide the mmproj"),    # llama.cpp
    (400, "qwen is not a multimodal model"),                                             # vLLM, text only
    (404, "No endpoints found that support image input"),                                # OpenRouter
    (400, "messages[1].content must be a string"),                                       # Groq
])
@pytest.mark.parametrize("kind", [{}, {"_completion": llm_core.StreamCompletion.STRICT}])  # chat and agent mode
async def test_the_next_message_is_answered(server, status, says, kind):
    server.update(status=status, says=says)
    chat = [{"role": "system", "content": "Be brief."}, user("What is this?", BAD), user("hi")]
    assert await ask(chat, **kind) == 'data: {"delta": "ok"'
    assert server["seen"][1:] == [[chat[0], user(f"What is this?\n{NOTE}"), UNSEEN, chat[2]]]
    assert images(chat) == ["BAD"]  # the saved chat keeps it, another model may be able to see it


@pytest.mark.parametrize("failed", [[], [STOPPED]])  # chat and agent mode
async def test_the_other_images_stay(server, failed):
    chat = [user("And this?", GOOD), answer("A cat."), user("What is this?", BAD), *failed, user("Which cat was it?")]
    assert await ask(chat) == 'data: {"delta": "ok"'
    assert [images(sent) for sent in server["seen"]] == [["GOOD", "BAD"], ["GOOD"]]


async def test_a_text_only_model_can_go_on_with_the_chat(server):
    server["refuses"] = bool
    chat = [user("What is this?", GOOD), answer("A cat."), user("hi")]
    assert await ask(chat) == 'data: {"delta": "ok"'
    assert server["seen"][1:] == [[user(f"What is this?\n{NOTE}"), chat[1], chat[2]]]


async def test_a_server_that_takes_one_image_gets_the_newest(server):
    server.update(refuses=lambda found: len(found) > 1, says="At most 1 image(s) may be provided in one prompt.")
    assert await ask([user("What is this?", BAD), answer("A cat."), user("And this?", GOOD)]) == 'data: {"delta": "ok"'
    assert images(server["seen"][-1]) == ["GOOD"]


async def test_a_refused_new_image_is_still_an_error(server):
    assert await ask([user("hi"), user("What is this?", BAD)]) == "event: error\ndata: {"[:20]
    assert len(server["seen"]) == 1


@pytest.mark.parametrize("status, says", [
    (400, "request (9000 tokens) exceeds the available context size (4096 tokens)"),
    (429, "Rate limit reached for images per minute"),
])
async def test_another_error_is_not_retried(server, status, says):
    server.update(status=status, says=says)
    assert await ask([user("What is this?", BAD), user("hi")]) == "event: error\ndata: {"[:20]
    assert len(server["seen"]) == 1


def test_messages_without_earlier_images_stay_the_same():
    assert without_refused_images([]) == []
    assert without_refused_images([user("hi"), user("What is this?", GOOD)]) == []
