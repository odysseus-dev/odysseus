"""Claude 5 on the native Anthropic path answers instead of coming back empty.

The fake API enforces the two documented rules that broke these models: Claude
4.7 and later reject `temperature`, and Claude 5 spends thinking tokens from
`max_tokens` before it writes any text.
"""

import httpx
import pytest
from fastapi import HTTPException

from src import llm_core

URL = "https://api.anthropic.com/v1"
HI = [{"role": "user", "content": "hi"}]
CLAUDE_5 = [
    "claude-opus-5-6", "claude-opus-5", "claude-sonnet-5-6", "claude-sonnet-5",
    "claude-haiku-5-5", "claude-haiku-5-5-20261001", "claude-fable-5-2", "claude-mythos-5-2",
    "anthropic/claude-sonnet-5-5",
]
OLDER = [
    "claude-sonnet-4-6", "claude-haiku-4-5", "claude-haiku-4-5-20251001", "claude-opus-4-6",
    "claude-sonnet-4-20250514", "claude-3-5-sonnet-20241022", "claude-3-haiku-20240307",
]


class FakeAnthropic:
    """Answers "ok" when the request is valid and leaves room after thinking."""

    def __init__(self):
        self.requests = []
        self.refuse = False

    def reply(self, payload):
        self.requests.append(payload)
        model = payload["model"]
        if "temperature" in payload and model not in OLDER:
            return 400, {"error": {"message": "temperature is deprecated for this model."}}
        effort = payload.get("output_config", {}).get("effort")
        thinking = 0 if model in OLDER else 300 if effort == "low" else 3000
        if self.refuse:
            return 200, {"model": model, "content": [], "stop_reason": "refusal"}
        if payload["max_tokens"] <= thinking:
            return 200, {"model": model, "stop_reason": "max_tokens",
                         "content": [{"type": "thinking", "thinking": "", "signature": "s"}]}
        return 200, {"model": model, "stop_reason": "end_turn", "content": [
            {"type": "thinking", "thinking": "", "signature": "s"}, {"type": "text", "text": "ok"},
        ]}


@pytest.fixture
def api(monkeypatch):
    fake = FakeAnthropic()

    def respond(payload):
        status, body = fake.reply(payload)
        return httpx.Response(status, json=body, request=httpx.Request("POST", URL))

    async def post_async(_client, _url, _headers, *, json, **_kwargs):
        return respond(json)

    monkeypatch.setattr(llm_core, "httpx_post_kimi_aware", lambda _u, _h, *, json, **_k: respond(json))
    monkeypatch.setattr(llm_core, "httpx_post_kimi_aware_async", post_async)
    monkeypatch.setattr(llm_core, "get_context_length", lambda *_a: 1_000_000)
    llm_core._response_cache.clear()
    yield fake
    llm_core._response_cache.clear()


@pytest.mark.parametrize("model", CLAUDE_5 + OLDER)
@pytest.mark.parametrize("limit", [5, 32, 200])
async def test_small_internal_calls_get_an_answer(api, model, limit):
    assert await llm_core.llm_call_async(
        URL, model, HI, temperature=0.3, max_tokens=limit) == "ok"
    assert llm_core.llm_call(
        URL, model, HI, temperature=0.4, max_tokens=limit, thinking_mode="off") == "ok"


@pytest.mark.parametrize("model", CLAUDE_5)
def test_no_limit_leaves_room_after_thinking(model):
    payload = llm_core._build_anthropic_payload(model, HI, 0.3, 0, stream=True)

    assert payload["max_tokens"] == llm_core.LLMConfig.DEFAULT_MAX_TOKENS
    assert "temperature" not in payload


@pytest.mark.parametrize("model", OLDER)
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("mode", [None, "off"])
def test_older_models_are_sent_what_they_were_before(model, stream, mode):
    def build(limit):
        return llm_core._build_anthropic_payload(
            model, HI, 0.3, limit, stream=stream, thinking_mode=mode)

    assert build(0)["max_tokens"] == 4096
    assert build(32)["max_tokens"] == 32
    assert build(32)["temperature"] == 0.3
    assert "output_config" not in build(32)


def test_streamed_chat_limit_is_sent_unchanged():
    payload = llm_core._build_anthropic_payload("claude-sonnet-5-6", HI, None, 2000, stream=True)

    assert payload["max_tokens"] == 2000
    assert "output_config" not in payload


@pytest.mark.parametrize("stream", [True, False])
def test_thinking_off_asks_for_low_effort_and_keeps_room(stream):
    payload = llm_core._build_anthropic_payload(
        "claude-opus-5-6", HI, None, 1536, stream=stream, thinking_mode="off")

    assert payload["output_config"] == {"effort": "low"}
    assert payload["max_tokens"] > 1536
    assert "thinking" not in payload


def test_added_room_stays_within_the_model_limit():
    payload = llm_core._build_anthropic_payload("claude-opus-5-6", HI, None, 127_000)

    assert payload["max_tokens"] == 128_000


@pytest.mark.parametrize("refuse, message", [(True, "declined"), (False, "output limit")])
async def test_a_stop_before_any_text_is_an_error(api, monkeypatch, refuse, message):
    api.refuse = refuse
    monkeypatch.setattr(llm_core, "_ANTHROPIC_THINKING_RESERVE", 0)

    with pytest.raises(HTTPException) as async_error:
        await llm_core.llm_call_async(URL, "claude-fable-5-2", HI, max_tokens=5)
    with pytest.raises(HTTPException) as sync_error:
        llm_core.llm_call(URL, "claude-fable-5-2", HI, max_tokens=5)

    for error in (async_error.value, sync_error.value):
        assert error.status_code == 502
        assert message in error.detail
        assert error.fallback_eligible is False
    assert len(api.requests) == 2


def test_text_cut_short_by_the_limit_is_still_returned():
    data = {"stop_reason": "max_tokens", "content": [{"type": "text", "text": "partial"}]}

    assert llm_core._anthropic_reply_text(data) == "partial"
