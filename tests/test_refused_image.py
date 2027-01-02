"""An image that the model server refuses must not break the rest of the chat."""
import json

import httpx
import pytest

from src import llm_core
from src.agent_runtime.completion import with_failure_note
from src.agent_runtime.provider_error import ProviderFailure
from src.clean_agent_preview import preview_model_response
from src.context_compactor import without_refused_images

GOOD = {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,GOOD"}}
BAD = {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,BAD"}}
NOTE = "[You cannot see this image. The model server did not accept it.]"
UNSEEN = {"role": "assistant", "content": NOTE[1:-1].replace("You cannot", "I could not")}
REFUSED = ProviderFailure(400).message
CUT_OFF = ProviderFailure(None, output_limit=True).message
URL = "http://127.0.0.1:9/v1"


def user(text, *images, **marks):
    return {"role": "user", "content": [{"type": "text", "text": text}, *images] if images else text, **marks}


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

    def http(request):
        state["seen"].append(json.loads(request.content)["messages"])
        if state["refuses"](images(state["seen"][-1])):
            return httpx.Response(state["status"], json={"error": {"message": state["says"]}})
        return httpx.Response(200)

    monkeypatch.setattr(llm_core, "_stream_llm_inner", inner)
    state["http"] = httpx.MockTransport(http)
    return state


async def chat(server, messages, **kwargs):
    return not (await anext(llm_core.stream_llm(URL, "m", messages, **kwargs))).startswith("event: error")


async def agent(server, messages, retries=0):
    budget = llm_core.StrictProviderRetry()
    budget.retries = retries
    return await chat(server, messages, _completion=llm_core.StreamCompletion.STRICT, _strict_retry=budget)


async def compact(server, messages, rounds=1):
    """Ajax: each round of a turn starts from the whole chat and is sent without ``stream_llm``."""
    turn = {}
    async with httpx.AsyncClient(transport=server["http"]) as client:
        for _ in range(rounds):
            try:
                async with preview_model_response(client, URL, {}, {"messages": messages, "max_tokens": 99}, turn):
                    pass
            except httpx.HTTPStatusError:
                return False
    return True


every_mode = pytest.mark.parametrize("ask", [chat, agent, compact])


@pytest.mark.parametrize("status, says", [
    (400, "Failed to load image or audio file"),                                         # Ollama
    (400, "Multimodal data provided, but model does not support multimodal requests."),  # Ollama, text only
    (400, "json: cannot unmarshal array into Go struct field ChatRequest.messages.content of type string"),  # #4249
    (500, "image input is not supported - hint: you may need to provide the mmproj"),    # llama.cpp
    (400, "qwen is not a multimodal model"),                                             # vLLM, text only
    (404, "No endpoints found that support image input"),                                # OpenRouter
    (400, "messages[1].content must be a string"),                                       # Groq
])
@every_mode
async def test_the_next_message_is_answered(server, status, says, ask):
    server.update(status=status, says=says)
    messages = [{"role": "system", "content": "Be brief."}, user("What is this?", BAD), user("hi")]
    assert await ask(server, messages)
    assert server["seen"][1:] == [[messages[0], user(f"What is this?\n{NOTE}"), UNSEEN, messages[2]]]
    assert images(messages) == ["BAD"]  # the saved chat keeps it, another model may be able to see it


@pytest.mark.parametrize("failed", [
    [],
    [answer(with_failure_note("", REFUSED))],
    [answer(with_failure_note("Let me look.", REFUSED))],
    [answer(f"Let me look.\n\n[Response stopped: {REFUSED}]")],
])
@every_mode
async def test_the_other_images_stay(server, failed, ask):
    cut_off = answer(f"A cat on\n\n[Response stopped: {CUT_OFF}]")  # the model did see this one
    assert await ask(server, [user("And this?", GOOD), cut_off, user("What is this?", BAD), *failed, user("Which cat was it?")])
    assert [images(sent) for sent in server["seen"]] == [["GOOD", "BAD"], ["GOOD"]]


@every_mode
async def test_a_text_only_model_can_go_on_with_the_chat(server, ask):
    server["refuses"] = bool
    messages = [user("What is this?", GOOD), answer("A cat."), user("hi")]
    assert await ask(server, messages)
    assert server["seen"][1:] == [[user(f"What is this?\n{NOTE}"), *messages[1:]]]


@every_mode
async def test_a_server_that_takes_one_image_gets_the_newest(server, ask):
    server.update(refuses=lambda found: len(found) > 1, says="At most 1 image(s) may be provided in one prompt.")
    assert await ask(server, [user("What is this?", BAD), answer("A cat."), user("And this?", GOOD)])
    assert images(server["seen"][-1]) == ["GOOD"]


@pytest.mark.parametrize("later", [
    [],
    [answer("Let me look."), user("Use only offered tools.", _agent_injected=True, _harness_control=True)],
    [answer("Let me look."), user("Answer now.", _agent_injected="context")],
    [answer("Let me look."), user("No tool call was made.", _harness_control=True)],
])
@every_mode
async def test_a_refused_new_image_is_still_an_error(server, later, ask):
    """Also in a later round, after the app itself added a message."""
    assert not await ask(server, [user("hi"), user("What is this?", BAD), *later])
    assert len(server["seen"]) == 1


@pytest.mark.parametrize("status, says", [
    (429, "Rate limit reached for images per minute"),
    (500, "Failed to provision backend"),
    (500, "The image worker crashed"),
    (404, "Model meta-llama/llama-3.2-11b-vision-instruct not found"),
    (404, "model 'vision' not found"),
    (400, "Unsupported parameter: reasoning_effort for model qwen-vision"),
    (400, "Unsupported parameter: 'max_tokens' is not supported with this vision model."),
])
@every_mode
async def test_another_error_is_not_retried(server, status, says, ask):
    server.update(status=status, says=says)
    assert not await ask(server, [user("What is this?", BAD), user("hi")])
    assert len(server["seen"]) == 1


@pytest.mark.parametrize("says", [
    "request (9000 tokens) exceeds the available context size (4096 tokens)",
    "request (9000 tokens) exceeds available context size (4096); image tokens: 5000",
])
async def test_a_full_context_is_left_to_its_own_recovery(server, says):
    server["says"] = says
    assert not await chat(server, [user("What is this?", BAD), user("hi")])
    assert len(server["seen"]) == 1


async def test_the_retry_limit_of_a_round_counts_for_images_too(server):
    server["refuses"] = bool
    messages = [user("And this?", GOOD), answer("A cat."), user("What is this?", BAD), user("And now?", GOOD)]
    for retries, requests in ((0, 3), (1, 2), (2, 1)):
        server["seen"].clear()
        assert not await agent(server, messages, retries)
        assert len(server["seen"]) == requests


async def test_the_compact_runtime_remembers_it_for_the_rest_of_the_turn(server):
    server["refuses"] = bool
    messages = [user("And this?", GOOD), answer("A cat."), user("What is this?", BAD), user("hi")]
    assert await compact(server, messages, rounds=4)
    assert [images(sent) for sent in server["seen"]] == [["GOOD", "BAD"], ["GOOD"], [], [], [], []]


def test_only_the_images_of_the_user_are_left_out():
    for role in ("assistant", "tool"):
        assert without_refused_images([user("Draw it."), {**user("Done.", GOOD), "role": role}, user("hi")]) == []
    assert without_refused_images([]) == []
    assert without_refused_images([user("hi"), user("What is this?", GOOD)]) == []


def test_image_refusal_handles_model_tags_field_paths_and_large_unmarshal_errors():
    from src.context_compactor import is_refused_image

    assert not is_refused_image(400, "llama3.2:vision requires --jinja")
    assert not is_refused_image(400, "model.vision rejected temperature")
    assert is_refused_image(400, "Invalid messages[1].content[1].image_url.url: expected valid URL")
    assert not is_refused_image(400, "unmarshal array into " * 5000)


@every_mode
async def test_background_result_context_does_not_mark_answered_image_unanswered(server, ask):
    bg = user(
        "Completed background research",
        metadata={"trusted": False, "source": "completed background research", "tool_gate_untrusted": True},
    )
    messages = [user("And this?", GOOD), bg, answer("A cat."), user("What is this?", BAD), user("hi")]
    assert await ask(server, messages)
    assert [images(sent) for sent in server["seen"]] == [["GOOD", "BAD"], ["GOOD"]]
    assert UNSEEN not in server["seen"][-1][:3]


async def test_compact_preview_keeps_metadata_for_newest_detection_and_strips_on_wire(server):
    source_ctx = user(
        "Previous turn source references",
        metadata={"trusted": False, "source": "previous turn source references", "tool_gate_untrusted": True},
    )
    messages = [user("hi"), user("What is this?", BAD), source_ctx]
    assert not await compact(server, messages)
    assert len(server["seen"]) == 1
    assert all("metadata" not in msg for msg in server["seen"][0])


async def test_compact_preview_context_scale_stays_1_on_first_context_recovery_after_image_retry():
    calls = []

    def http(request):
        calls.append(json.loads(request.content)["messages"])
        if len(calls) == 1:
            return httpx.Response(400, json={"error": {"message": "Failed to load image or audio file"}})
        if len(calls) == 2:
            return httpx.Response(
                400,
                json={"error": {"message": "request (9000 tokens) exceeds the available context size (4096 tokens)"}},
            )
        return httpx.Response(200)

    turn = {}
    messages = [user("What is this?", BAD), user("hi")]
    async with httpx.AsyncClient(transport=httpx.MockTransport(http)) as client:
        async with preview_model_response(client, URL, {}, {"messages": messages, "max_tokens": 99}, turn):
            pass
    assert turn["attempts"] == 2
    assert turn["refused_images"] == 1
    assert turn["context_attempts"] == 1
    assert turn["scale"] == 1
