"""Unit tests for bounded provider round processing."""
import asyncio
import json
import pytest

from src.agent_runtime.provider_round import (
    ProviderRoundCallbacks,
    ProviderRoundConfig,
    ProviderRoundConsumer,
    incremental_qwen_visible_text,
    strip_doc_model_artifacts,
)
from src.agent_runtime.provider_stream import UsageObservation


async def _async_stream(chunks: list[str]):
    for chunk in chunks:
        yield chunk


@pytest.mark.asyncio
async def test_normal_text_and_reasoning_accumulation():
    chunks = [
        'data: {"delta": "Hello "}\n\n',
        'data: {"delta": "world!", "thinking": "Let me think"}\n\n',
        'data: {"delta": "more thinking", "thinking": true}\n\n',
        'data: {"delta": "everyone!"}\n\n',
    ]
    config = ProviderRoundConfig(round_num=1)
    consumer = ProviderRoundConsumer(_async_stream(chunks), config)

    events = [chunk async for chunk in consumer.stream_events()]

    assert len(events) == 4
    result = consumer.get_result()
    assert result.round_response == "Hello everyone!"
    assert result.full_response == "Hello everyone!"
    assert result.round_reasoning == "world!more thinking"
    assert result.round_first_event_logged is True
    assert result.first_token_received is True


@pytest.mark.asyncio
async def test_native_tool_calls_observation():
    calls = [
        {"id": "call_1", "type": "function", "function": {"name": "read_file", "arguments": '{"path": "a.txt"}'}}
    ]
    chunks = [
        f'data: {json.dumps({"type": "tool_calls", "calls": calls})}\n\n',
        'data: {"delta": "Final message."}\n\n',
    ]
    config = ProviderRoundConfig(round_num=1)
    consumer = ProviderRoundConsumer(_async_stream(chunks), config)

    events = [chunk async for chunk in consumer.stream_events()]

    # tool_calls does not emit an SSE event directly unless compaction occurs
    assert len(events) == 1
    result = consumer.get_result()
    assert len(result.native_tool_calls) == 1
    assert result.native_tool_calls[0]["function"]["name"] == "read_file"
    assert result.round_response == "Final message."


@pytest.mark.asyncio
async def test_api_model_tool_markup_buffering():
    chunks = [
        'data: {"delta": "Preliminary text. <tool_call>"}\n\n',
        f'data: {json.dumps({"delta": json.dumps({"name": "bash", "arguments": {"cmd": "ls"}})})}\n\n',
        'data: {"delta": "</tool_call> Trailing note."}\n\n',
    ]
    config = ProviderRoundConfig(round_num=1, is_api_model=True)
    consumer = ProviderRoundConsumer(_async_stream(chunks), config)

    events = [chunk async for chunk in consumer.stream_events()]

    # Intermediate tool markup should be withheld from visible stream deltas
    assert len(events) == 1
    parsed = json.loads(events[0][6:])
    assert parsed["delta"] == "Preliminary text.  Trailing note."
    # The full raw markup is preserved in round_response for tool parsing
    result = consumer.get_result()
    assert "<tool_call>" in result.round_response
    assert "</tool_call>" in result.round_response


@pytest.mark.asyncio
async def test_invalid_json_and_malformed_payload():
    chunks = [
        'data: not valid json\n\n',
        'data: [1, 2, 3]\n\n',  # valid JSON but not dict
        'data: {"delta": "valid"}\n\n',
    ]
    # In round 1, invalid JSON is yielded through
    config = ProviderRoundConfig(round_num=1)
    consumer = ProviderRoundConsumer(_async_stream(chunks), config)

    events = [chunk async for chunk in consumer.stream_events()]
    assert len(events) == 2
    assert events[0] == 'data: not valid json\n\n'
    assert json.loads(events[1][6:])["delta"] == "valid"

    # In round 2, invalid JSON is dropped
    config2 = ProviderRoundConfig(round_num=2)
    consumer2 = ProviderRoundConsumer(_async_stream(chunks), config2)
    events2 = [chunk async for chunk in consumer2.stream_events()]
    assert len(events2) == 1
    assert json.loads(events2[0][6:])["delta"] == "valid"


@pytest.mark.asyncio
async def test_fallback_event_and_coordinator_callback():
    fallback_received = []

    def on_fallback_cb(data):
        fallback_received.append(data)
        data["pinned_for_run"] = True

    chunks = [
        'data: {"type": "fallback", "selected_model": "mod-a", "answered_by": "mod-b", "candidate_index": 1}\n\n',
        'data: {"delta": "Output from mod-b"}\n\n',
    ]
    callbacks = ProviderRoundCallbacks(on_fallback=on_fallback_cb)
    config = ProviderRoundConfig(round_num=1, actual_model="mod-a")
    consumer = ProviderRoundConsumer(_async_stream(chunks), config, callbacks=callbacks)

    events = [chunk async for chunk in consumer.stream_events()]

    assert len(events) == 2
    fb_data = json.loads(events[0][6:])
    assert fb_data["type"] == "fallback"
    assert fb_data["answered_by"] == "mod-b"
    assert fb_data["pinned_for_run"] is True
    assert fb_data["round"] == 1
    assert len(fallback_received) == 1

    result = consumer.get_result()
    assert result.actual_model == "mod-b"
    assert result.round_actual_model == "mod-b"
    assert result.candidate_index == 1


@pytest.mark.asyncio
async def test_compaction_check_callback():
    applied = False

    def compaction_cb(candidate_idx):
        nonlocal applied
        if candidate_idx == 1 and not applied:
            applied = True
            return 8192
        return None

    chunks = [
        'data: {"type": "fallback", "candidate_index": 1, "answered_by": "mod-b"}\n\n',
        'data: {"delta": "ok"}\n\n',
    ]
    callbacks = ProviderRoundCallbacks(on_compaction_check=compaction_cb)
    config = ProviderRoundConfig(round_num=1)
    consumer = ProviderRoundConsumer(_async_stream(chunks), config, callbacks=callbacks)

    events = [chunk async for chunk in consumer.stream_events()]

    # Should have: compacted event, fallback event, delta event
    assert len(events) == 3
    comp_data = json.loads(events[0][6:])
    assert comp_data["type"] == "compacted"
    assert comp_data["context_length"] == 8192


@pytest.mark.asyncio
async def test_error_event_with_coordinator_retry():
    def on_error_cb(chunk, cons):
        # Simulate workspace retry decision
        cons.retry_max_tokens = 1024
        return None

    chunks = [
        'event: error\ndata: {"error": "context overflow"}\n\n',
        'data: {"delta": "should not be processed"}\n\n',
    ]
    callbacks = ProviderRoundCallbacks(on_error=on_error_cb)
    config = ProviderRoundConfig(round_num=1)
    consumer = ProviderRoundConsumer(_async_stream(chunks), config, callbacks=callbacks)

    events = [chunk async for chunk in consumer.stream_events()]

    assert len(events) == 0  # retry suppresses the error event
    result = consumer.get_result()
    assert result.retry_max_tokens == 1024
    assert result.round_response == ""


@pytest.mark.asyncio
async def test_error_event_with_terminal_recovery():
    def on_error_cb(chunk, cons):
        cons.is_terminal = True
        return [
            chunk,
            f'data: {json.dumps({"type": "final_response", "content": "Recovered text"})}\n\n'
        ]

    chunks = [
        'event: error\ndata: {"error": "timeout"}\n\n',
    ]
    callbacks = ProviderRoundCallbacks(on_error=on_error_cb)
    config = ProviderRoundConfig(round_num=1)
    consumer = ProviderRoundConsumer(_async_stream(chunks), config, callbacks=callbacks)

    events = [chunk async for chunk in consumer.stream_events()]

    assert len(events) == 2
    assert events[0].startswith("event: error")
    assert json.loads(events[1][6:])["type"] == "final_response"
    result = consumer.get_result()
    assert result.is_terminal is True


@pytest.mark.asyncio
async def test_error_payload_formatting():
    chunks = [
        'data: {"error": "upstream rate limited"}\n\n',
    ]
    config = ProviderRoundConfig(round_num=1)
    consumer = ProviderRoundConsumer(_async_stream(chunks), config)

    events = [chunk async for chunk in consumer.stream_events()]
    assert len(events) == 1
    assert "*[Stream error: upstream rate limited]*" in events[0]


@pytest.mark.asyncio
async def test_usage_observation_callback():
    observed = []
    callbacks = ProviderRoundCallbacks(on_usage=lambda obs: observed.append(obs))

    chunks = [
        'data: {"type": "usage", "data": {"model": "m1", "input_tokens": 10, "output_tokens": 20}}\n\n',
    ]
    config = ProviderRoundConfig(round_num=1)
    consumer = ProviderRoundConsumer(_async_stream(chunks), config, callbacks=callbacks)

    events = [chunk async for chunk in consumer.stream_events()]
    assert len(events) == 0  # usage is not forwarded as delta
    assert len(observed) == 1
    assert observed[0].model == "m1"
    assert observed[0].input_tokens == 10
    assert observed[0].output_tokens == 20


@pytest.mark.asyncio
async def test_qwen_incremental_visible_text():
    chunks = [
        'data: {"delta": "<think>private analysis</think>Clean answer"}\n\n',
    ]
    config = ProviderRoundConfig(
        round_num=1,
        ody_qwen_finetune_model=True,
    )
    consumer = ProviderRoundConsumer(_async_stream(chunks), config)

    events = [chunk async for chunk in consumer.stream_events()]
    assert len(events) == 1
    data = json.loads(events[0][6:])
    assert data["delta"] == "Clean answer"


@pytest.mark.asyncio
async def test_stream_cancellation_cleanup():
    cancelled = False

    async def infinite_stream():
        nonlocal cancelled
        try:
            while True:
                yield 'data: {"delta": "tick"}\n\n'
                await asyncio.sleep(0.01)
        finally:
            cancelled = True

    config = ProviderRoundConfig(round_num=1)
    consumer = ProviderRoundConsumer(infinite_stream(), config)

    from contextlib import aclosing

    async def consume():
        count = 0
        async with aclosing(consumer.stream_events()) as stream:
            async for _ in stream:
                count += 1
                if count == 2:
                    break

    await consume()
    # Ensure stream was unrolled and generator cleanup triggered
    await asyncio.sleep(0.02)
    assert cancelled is True
