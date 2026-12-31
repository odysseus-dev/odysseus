"""A reply cut off by its output limit says so, instead of claiming a failed request."""
import json

import pytest

from src import llm_core
from src.agent_runtime.provider_error import OUTPUT_LIMIT_MESSAGE, ProviderFailure, parse_provider_failure
from tests.approval_security_helpers import security_admin  # noqa: F401  (fixture)
from tests.test_canonical_execution_candidate import event, request, run
from tests.test_foreground_model_routing import _RouteRequest, _chat_stream_endpoint

LIMIT = llm_core._incomplete_stream_event(truncated=True)


def test_only_the_apps_own_wording_counts_as_the_limit():
    assert parse_provider_failure(LIMIT).message == OUTPUT_LIMIT_MESSAGE
    assert parse_provider_failure(llm_core._incomplete_stream_event()).message == "Model request failed (HTTP 502)"
    lookalike = 'event: error\ndata: {"status": 502, "error": "output was truncated sk-secret"}\n\n'
    assert parse_provider_failure(lookalike).message == "Model request failed (HTTP 502)"


@pytest.mark.parametrize("value, message", [
    ({"status": 502, "message": OUTPUT_LIMIT_MESSAGE}, OUTPUT_LIMIT_MESSAGE),
    ({"status": 503, "message": "sk-secret"}, "Model request failed (HTTP 503)"),
    ({"message": "sk-secret"}, "Model request failed"),
    (None, "Model request failed"),
    ("text", "Model request failed"),
])
def test_metadata_never_brings_its_own_wording(value, message):
    assert ProviderFailure.from_dict(value).message == message


@pytest.mark.parametrize("deltas, saved", [
    (['data: {"delta": "Once upon"}\n\n'], "Once upon\n\n[Response stopped: The reply reached the output limit]"),
    ([], "[Response stopped: The reply reached the output limit]"),
], ids=["with text", "only hidden reasoning"])
async def test_chat_keeps_the_reply_and_why_it_stopped(monkeypatch, deltas, saved):
    captured = {}
    endpoint = _chat_stream_endpoint(
        monkeypatch, "chat", captured, chat_chunks=[*deltas, LIMIT], capture_completion=True)
    response = await endpoint(_RouteRequest("chat"))
    emitted = [chunk async for chunk in response.body_iterator]

    assert any(chunk.startswith("event: error") for chunk in emitted)
    (args, _kwargs), = captured["saved"]
    assert args[3] == saved
    assert args[4]["failed"] is True
    assert args[4]["failure"] == {"status": 502, "message": OUTPUT_LIMIT_MESSAGE}


async def test_other_failures_without_any_text_still_save_nothing(monkeypatch):
    captured = {}
    error = 'event: error\ndata: {"status": 503, "error": "x"}\n\n'
    endpoint = _chat_stream_endpoint(monkeypatch, "chat", captured, chat_chunks=[error], capture_completion=True)
    response = await endpoint(_RouteRequest("chat"))
    _ = [chunk async for chunk in response.body_iterator]
    assert not captured.get("saved")


async def test_agent_names_the_limit(monkeypatch, security_admin):  # noqa: F811
    async def provider(url, model, messages, *, headers, **options):
        yield event({"delta": "Half of the"})
        yield LIMIT

    monkeypatch.setattr(llm_core, "stream_llm", provider)
    _chunks, events = await run(request(security_admin, "main"))
    terminal = next(item["data"] for item in events if item.get("type") == "agent_terminal")
    assert terminal["failure"] == {"status": 502, "message": OUTPUT_LIMIT_MESSAGE}
    final = json.dumps(events)
    assert "The task is incomplete: The reply reached the output limit." in final
    assert "Model request failed" not in final
