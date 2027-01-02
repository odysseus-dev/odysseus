import asyncio
import json

import pytest

from src import llm_core
from src.generation_budget import (
    context_safety_margin,
    estimate_multimodal_image_tokens,
    estimate_tool_schema_tokens,
    fit_output_token_budget,
    parse_context_error,
    plan_context_recovery,
)


def test_large_local_context_budget_keeps_provider_serialization_headroom():
    # vLLM's final chat-template/VL tokenization can exceed the generic text
    # estimate.  The margin must be large enough to avoid an exact-boundary
    # request that fails and has to be retried.
    assert context_safety_margin(32768) >= 1024


def test_output_budget_accounts_for_messages_tools_and_headroom():
    messages = [{"role": "user", "content": "x" * 4000}]
    tools = [{
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "y" * 1000,
            "parameters": {"type": "object", "properties": {}},
        },
    }]

    bounded = fit_output_token_budget(4096, 4096, messages, tools)

    assert estimate_tool_schema_tokens(tools) > 250
    assert 1 <= bounded < 4096


def test_output_budget_reserves_visual_patch_tokens_for_image_blocks():
    messages = [{
        "role": "user",
        "content": [
            {"type": "text", "text": "Please inspect this image."},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
        ],
    }]

    # With no visual reserve, a short text prompt would permit almost the full
    # window for output.  The image reserve keeps room for provider-side VL
    # patch tokenization, which happens after the generic serializer.
    bounded = fit_output_token_budget(32768, 32768, messages)

    assert estimate_multimodal_image_tokens(messages) >= 1024
    assert bounded <= 32768 - 1024 - 256


def test_output_budget_adds_tool_schemas_to_provider_observed_input():
    tools = [{
        "type": "function",
        "function": {
            "name": "inspect_state",
            "description": "x" * 2000,
            "parameters": {"type": "object", "properties": {}},
        },
    }]

    bounded = fit_output_token_budget(
        4096,
        32768,
        [{"role": "user", "content": "ignored when observed tokens exist"}],
        tools,
        observed_input_tokens=28600,
    )

    assert 1 <= bounded < 4096


def test_context_error_parser_reads_openai_compatible_counts():
    details = parse_context_error(
        "This model's maximum context length is 32,768 tokens. "
        "Your request has 30,000 input tokens and requested 8,192 output tokens."
    )

    assert details is not None
    assert details.context_limit == 32768
    assert details.input_tokens == 30000


def test_context_error_parser_reads_parenthesized_vllm_counts():
    details = parse_context_error(
        "Input length (37,184) exceeds model's maximum context length (32,768)."
    )

    assert details is not None
    assert details.context_limit == 32768
    assert details.input_tokens == 37184


def test_context_error_parser_reads_vllm_is_only_limit_wording():
    details = parse_context_error(
        "You passed 30721 input tokens and requested 2048 output tokens. "
        "However, the model's context length is only 32768 tokens, resulting "
        "in a maximum input length of 30720 tokens."
    )

    assert details is not None
    assert details.context_limit == 32768
    assert details.input_tokens == 30721


def test_recovery_allowance_strictly_decreases_from_failed_value():
    plan = plan_context_recovery(
        "maximum context length is 32768; request has 30000 input tokens",
        8192,
        [{"role": "user", "content": "work"}],
    )

    assert plan is not None
    assert 1 <= plan.max_tokens < 8192
    assert plan.max_tokens <= 2768


def test_vllm_input_only_overflow_recovers_when_output_is_provider_default():
    plan = plan_context_recovery(
        "Input length (16,403) exceeds model's maximum context length (16,384).",
        0,
        [{"role": "user", "content": "work"}],
    )

    assert plan is not None
    assert plan.max_tokens == 1024
    assert plan.context_limit == 16384
    assert plan.observed_input_tokens == 16403


def test_vllm_lower_bound_error_uses_conservative_retry_budget():
    message = (
        "This model's maximum context length is 32768 tokens. However, you "
        "requested 7595 output tokens and your prompt contains at least 25174 "
        "input tokens, for a total of at least 32769 tokens."
    )

    details = parse_context_error(message)
    plan = plan_context_recovery(
        message,
        7595,
        [{"role": "user", "content": "x" * 1000}],
    )

    assert details is not None
    assert details.input_tokens_is_lower_bound is True
    assert plan is not None
    assert plan.max_tokens == 1024


def test_non_context_error_has_no_recovery_plan():
    assert plan_context_recovery(
        "provider is temporarily unavailable",
        8192,
        [{"role": "user", "content": "work"}],
    ) is None


def test_fallback_stream_retries_same_candidate_with_smaller_allowance(monkeypatch):
    calls = []

    async def fake_stream(url, model, messages, **kwargs):
        calls.append((model, kwargs["max_tokens"]))
        if len(calls) == 1:
            yield (
                'event: error\ndata: {"status": 400, "text": '
                '"maximum context length is 32768; request has 30000 input tokens"}\n\n'
            )
            return
        yield 'data: {"delta": "recovered"}\n\n'
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(llm_core, "stream_llm", fake_stream)

    async def run():
        return [
            chunk
            async for chunk in llm_core.stream_llm_with_fallback(
                [("u1", "primary", {}), ("u2", "backup", {})],
                [{"role": "user", "content": "work"}],
                max_tokens=8192,
            )
        ]

    chunks = asyncio.run(run())

    assert [model for model, _ in calls] == ["primary", "primary"]
    assert calls[1][1] < calls[0][1]
    assert any("recovered" in chunk for chunk in chunks)
    assert not any('"type": "fallback"' in chunk for chunk in chunks)


def test_fallback_stream_proactively_caps_output_to_context(monkeypatch):
    calls = []

    async def fake_stream(url, model, messages, **kwargs):
        calls.append(kwargs["max_tokens"])
        yield 'data: {"delta": "ok"}\n\n'
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(llm_core, "stream_llm", fake_stream)
    monkeypatch.setattr(llm_core, "get_context_length", lambda url, model: 4096)

    async def run():
        return [
            chunk
            async for chunk in llm_core.stream_llm_with_fallback(
                [("u1", "primary", {})],
                [{"role": "user", "content": "x" * 12000}],
                max_tokens=4096,
            )
        ]

    chunks = asyncio.run(run())

    assert calls
    assert 1 <= calls[0] < 4096
    assert any("ok" in chunk for chunk in chunks)


def test_context_recovery_allows_one_conservative_second_trim(monkeypatch):
    calls = []

    async def fake_stream(url, model, messages, **kwargs):
        calls.append((model, kwargs["max_tokens"], list(messages)))
        if len(calls) <= 2:
            observed = 30000 if len(calls) == 1 else 37212
            yield (
                'event: error\ndata: {"status": 400, "text": '
                f'"maximum context length is 32768; request has {observed} input tokens"}}\n\n'
            )
            return
        yield 'data: {"delta": "recovered"}\n\n'
        yield "data: [DONE]\n\n"

    trim_budgets = []
    prune_limits = []

    def fake_trim(messages, context_length, reserve_tokens=0):
        trim_budgets.append((context_length, reserve_tokens))
        return list(messages)

    def fake_prune(messages, *, max_images):
        prune_limits.append(max_images)
        return list(messages)

    monkeypatch.setattr(llm_core, "stream_llm", fake_stream)
    monkeypatch.setattr("src.context_compactor.trim_for_context", fake_trim)
    monkeypatch.setattr(
        "src.context_compactor.prune_multimodal_images",
        fake_prune,
        raising=False,
    )

    async def run():
        return [
            chunk
            async for chunk in llm_core.stream_llm_with_fallback(
                [("u1", "primary", {})],
                [{
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "work"},
                        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
                    ],
                }],
                max_tokens=8192,
            )
        ]

    chunks = asyncio.run(run())

    assert len(calls) == 3
    assert len(trim_budgets) == 2
    assert trim_budgets[0][0] <= 32768 - estimate_multimodal_image_tokens(calls[0][2])
    assert trim_budgets[1][0] < trim_budgets[0][0]
    assert prune_limits == [4]
    assert any("recovered" in chunk for chunk in chunks)


def test_context_recovery_retries_transport_wrapper_after_overflow(monkeypatch):
    calls = []
    trim_budgets = []
    prune_limits = []

    async def fake_stream(url, model, messages, **kwargs):
        calls.append((model, kwargs["max_tokens"], list(messages)))
        if len(calls) == 1:
            yield (
                'event: error\ndata: {"status": 400, "text": '
                '"maximum context length is 32768; request has 30000 input tokens"}\n\n'
            )
            return
        if len(calls) == 2:
            yield 'event: error\ndata: {"status": 502, "error": "Upstream protocol error", "fallback_eligible": false}\n\n'
            return
        yield 'data: {"delta": "recovered"}\n\n'
        yield "data: [DONE]\n\n"

    def fake_trim(messages, context_length, reserve_tokens=0):
        trim_budgets.append((context_length, reserve_tokens))
        return list(messages)

    def fake_prune(messages, *, max_images):
        prune_limits.append(max_images)
        return list(messages)

    monkeypatch.setattr(llm_core, "stream_llm", fake_stream)
    monkeypatch.setattr("src.context_compactor.trim_for_context", fake_trim)
    monkeypatch.setattr("src.context_compactor.prune_multimodal_images", fake_prune)

    async def run():
        return [
            chunk
            async for chunk in llm_core.stream_llm_with_fallback(
                [("u1", "primary", {})],
                [{"role": "user", "content": "work"}],
                max_tokens=8192,
            )
        ]

    chunks = asyncio.run(run())

    assert len(calls) == 3
    assert len(trim_budgets) == 2
    assert prune_limits == [0]
    assert trim_budgets[1][0] < trim_budgets[0][0]
    assert any("recovered" in chunk for chunk in chunks)
    assert not any(chunk.startswith("event: error") for chunk in chunks)


LLAMACPP_OVERFLOW = (
    'local endpoint returned HTTP 400: request ({used} tokens) exceeds the available '
    "context size ({limit} tokens), try increasing it"
)


def test_llamacpp_overflow_is_understood():
    details = parse_context_error(LLAMACPP_OVERFLOW.format(used=12345, limit=8192))
    assert (details.input_tokens, details.context_limit) == (12345, 8192)
    assert details.input_tokens_is_lower_bound is False


@pytest.mark.parametrize("failed, requested, limit, allowance", [
    (0, 0, 8192, 1024),        # provider default
    (1, 4096, 8192, 1024),     # fitted down to one token by the full window
    (1, 64, 8192, 64),
    (1, 1, 8192, 1),           # really wanted one token
    (1, None, 8192, 1),
    (2000, 4096, 8192, 1024),
    (0, 0, 2048, 512),         # a small window keeps room for the question
])
def test_a_prompt_that_is_too_long_still_leaves_room_to_answer(failed, requested, limit, allowance):
    plan = plan_context_recovery(
        LLAMACPP_OVERFLOW.format(used=limit * 2, limit=limit), failed,
        [{"role": "user", "content": "work"}], requested_max_tokens=requested)
    assert plan.max_tokens == allowance


def test_history_is_trimmed_by_what_the_provider_counted(monkeypatch):
    """Digits cost three times our estimate; one retry must be enough."""
    from src import llm_core
    from src.model_context import estimate_tokens

    limit, factor, attempts = 8192, 3, []

    async def provider(url, model, messages, **options):
        used = estimate_tokens(messages) * factor
        attempts.append((used, options["max_tokens"], len(messages)))
        if used + 1 > limit:
            yield 'event: error\ndata: ' + json.dumps(
                {"status": 400, "text": LLAMACPP_OVERFLOW.format(used=used, limit=limit)}) + "\n\n"
            return
        yield 'data: {"delta": "answer"}\n\n'
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(llm_core, "stream_llm", provider)
    monkeypatch.setattr(llm_core, "get_context_length", lambda url, model: limit)
    history = [{"role": "user" if i % 2 == 0 else "assistant", "content": "31415926 " * 120} for i in range(24)]
    history.append({"role": "user", "content": "the question"})

    async def run():
        return [chunk async for chunk in llm_core.stream_llm_with_fallback(
            [("http://127.0.0.1:1/v1", "m", {})], history, max_tokens=4096)]

    chunks = asyncio.run(run())
    assert any("answer" in chunk for chunk in chunks)
    assert len(attempts) == 2
    used, allowance, kept = attempts[1]
    assert allowance == 1024
    assert limit // 3 < used <= limit - allowance  # uses the window, and leaves room to answer
    assert kept > 2


AJAX = "pewdsiepie/Ajax-9B-MLX-4bit"
AJAX_URL = "http://127.0.0.1:1/v1"


@pytest.fixture
def ajax_server(monkeypatch):
    """A local server whose window can change, and the requests that reach it."""
    from src import model_context, model_customization

    class Server:
        window = 128000
        known = True
        override = None
        lookups = 0
        payloads = []

        def query(self, url, model):
            self.lookups += 1
            return self.window, self.known

    server = Server()
    server.payloads = []
    monkeypatch.setattr(model_context, "_recent_context_cache", {})
    monkeypatch.setattr(model_context, "_RECENT_CONTEXT_SECONDS", 0.0)
    monkeypatch.setattr(model_context, "_query_context_length", server.query)
    monkeypatch.setattr(model_customization, "context_window_override", lambda url, model: server.override)
    return server


def _sent_by_stream(monkeypatch, server, max_tokens=0):
    """The output budget of the request a direct ``stream_llm`` call builds (skill tests)."""
    async def inner(url, model, messages, **options):
        server.payloads.append(llm_core._openai_stream_payload(
            url, url, "openai", model, messages, 0.3, options["max_tokens"], None, None, False, None))
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(llm_core, "_stream_llm_inner", inner)

    async def run():
        return [chunk async for chunk in llm_core.stream_llm(
            AJAX_URL, AJAX, [{"role": "user", "content": "work"}], max_tokens=max_tokens)]

    asyncio.run(run())
    return server.payloads[-1]["max_tokens"]


@pytest.mark.parametrize("window, known, budget", [
    (4096, True, 1024), (16384, True, 2048), (32768, True, 4096),
    (65536, True, 8192), (262144, True, 8192), (128000, False, 8192),
])
def test_ajax_without_a_budget_gets_one_that_fits_the_window(monkeypatch, ajax_server, window, known, budget):
    # Nothing has looked the window up before: a skill test is often the first request.
    ajax_server.window, ajax_server.known = window, known
    assert _sent_by_stream(monkeypatch, ajax_server) == budget


def test_ajax_default_budget_follows_the_admin_window(monkeypatch, ajax_server):
    ajax_server.override = 16384
    assert _sent_by_stream(monkeypatch, ajax_server) == 2048
    assert ajax_server.lookups == 0


def test_ajax_default_budget_follows_a_restarted_server(monkeypatch, ajax_server):
    from src.model_context import get_context_length

    ajax_server.window = 65536
    get_context_length(AJAX_URL + "/chat/completions", AJAX)
    assert _sent_by_stream(monkeypatch, ajax_server) == 8192
    ajax_server.window = 16384
    assert _sent_by_stream(monkeypatch, ajax_server) == 2048
    ajax_server.window, ajax_server.known = 128000, False
    assert _sent_by_stream(monkeypatch, ajax_server) == 8192


def test_ajax_keeps_an_explicit_budget(monkeypatch, ajax_server):
    ajax_server.window = 16384
    assert _sent_by_stream(monkeypatch, ajax_server, max_tokens=600) == 600
    assert ajax_server.lookups == 0


@pytest.mark.parametrize("url, model", [
    ("http://127.0.0.1:1/v1", "llama3.1"),
    ("https://api.example.com/v1", AJAX),
    ("http://127.0.0.1:11434/api", AJAX),
])
def test_other_models_and_servers_get_no_default_budget(ajax_server, url, model):
    assert llm_core._default_output_budget(url, model, 0) == 0
    assert ajax_server.lookups == 0


def _chat(provider, monkeypatch, content="work"):
    monkeypatch.setattr(llm_core, "stream_llm", provider)

    async def run():
        return [chunk async for chunk in llm_core.stream_llm_with_fallback(
            [(AJAX_URL, AJAX, {})], [{"role": "user", "content": content}], max_tokens=0)]

    return asyncio.run(run())


def test_ajax_default_budget_is_fitted_to_a_nearly_full_chat(monkeypatch, ajax_server):
    ajax_server.window = 32768
    sent = []

    async def provider(url, model, messages, **options):
        sent.append((options["max_tokens"], llm_core.get_context_length(url, model)))
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(llm_core, "get_context_length", lambda url, model: ajax_server.window)
    _chat(provider, monkeypatch, content="word " * 20000)
    assert 1 <= sent[0][0] < 4096


def test_ajax_chat_without_a_budget_recovers_from_a_rejected_one(monkeypatch, ajax_server):
    sent = []

    async def provider(url, model, messages, **options):
        sent.append(options["max_tokens"])
        if len(sent) == 1:
            yield ('event: error\ndata: {"status": 400, "text": "maximum context length is 32768; '
                   'request has 28000 input tokens"}\n\n')
            return
        yield 'data: {"delta": "recovered"}\n\n'
        yield "data: [DONE]\n\n"

    chunks = _chat(provider, monkeypatch)
    assert sent[0] == 8192
    assert 1 <= sent[1] <= 4096
    assert any("recovered" in chunk for chunk in chunks)


def test_ajax_async_call_without_a_budget_gets_the_default(monkeypatch, ajax_server):
    seen = {}

    async def collect(stream, *args, **kwargs):
        await stream.aclose()
        return "ok", AJAX

    def fake_stream(url, model, messages, **options):
        seen.update(options)

        async def empty():
            yield ""
        return empty()

    llm_core._response_cache.clear()
    ajax_server.window = 32768
    monkeypatch.setattr(llm_core, "_collect_streamed_text", collect)
    monkeypatch.setattr(llm_core, "stream_llm", fake_stream)
    asyncio.run(llm_core.llm_call_async(
        AJAX_URL, AJAX, [{"role": "user", "content": "work"}], max_tokens=0, stream=True))
    assert seen["max_tokens"] == 4096


def test_ajax_direct_stream_fits_default_budget_to_nearly_full_prompt(monkeypatch, ajax_server):
    ajax_server.window = 32768

    async def inner(url, model, messages, **options):
        ajax_server.payloads.append(llm_core._openai_stream_payload(
            url, url, "openai", model, messages, 0.3, options["max_tokens"], None, None, False, None))
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(llm_core, "_stream_llm_inner", inner)

    async def run():
        return [chunk async for chunk in llm_core.stream_llm(
            AJAX_URL, AJAX, [{"role": "user", "content": "word " * 20000}], max_tokens=0)]

    asyncio.run(run())
    assert 1 <= ajax_server.payloads[-1]["max_tokens"] < 4096
    assert ajax_server.lookups == 1


def test_ajax_sync_call_fits_default_budget_to_nearly_full_prompt(monkeypatch, ajax_server):
    ajax_server.window = 32768
    sent = []

    class FakeResp:
        status_code = 200
        is_success = True
        text = ""

        def json(self):
            return {"choices": [{"message": {"content": "ok"}}]}

    def fake_post(url, headers, json=None, timeout=None):
        sent.append(json["max_tokens"])
        return FakeResp()

    llm_core._response_cache.clear()
    llm_core._response_model_cache.clear()
    monkeypatch.setattr(llm_core, "httpx_post_kimi_aware", fake_post)
    monkeypatch.setattr(llm_core, "_is_host_dead", lambda _url: False)
    result = llm_core.llm_call(
        AJAX_URL, AJAX, [{"role": "user", "content": "word " * 20000}], max_tokens=0)
    assert result == "ok"
    assert 1 <= sent[-1] < 4096
    assert ajax_server.lookups == 1


def test_ajax_default_budget_skips_network_lookup_for_dead_host(monkeypatch, ajax_server):
    monkeypatch.setattr(llm_core, "_is_host_dead", lambda _url: True)
    budget, window = llm_core._default_output_budget_with_window(AJAX_URL, AJAX, 0)
    assert budget == 8192
    assert window == 0
    assert ajax_server.lookups == 0


def test_ajax_fallback_reuses_window_without_second_lookup(monkeypatch, ajax_server):
    ajax_server.window = 32768
    sent = []

    async def provider(url, model, messages, **options):
        sent.append(options["max_tokens"])
        yield "data: [DONE]\n\n"

    _chat(provider, monkeypatch, content="word " * 20000)
    assert 1 <= sent[0] < 4096
    assert ajax_server.lookups == 1


def test_ajax_fallback_unknown_window_skips_redundant_context_lookup(monkeypatch, ajax_server):
    ajax_server.window, ajax_server.known = 128000, False
    sent = []

    async def provider(url, model, messages, **options):
        sent.append(options["max_tokens"])
        yield "data: [DONE]\n\n"

    _chat(provider, monkeypatch, content="work")
    assert sent == [8192]
    assert ajax_server.lookups == 1
