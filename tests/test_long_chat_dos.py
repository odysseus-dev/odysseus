"""Regression coverage for bounded context trimming, compaction, and chat input handling."""

import asyncio
import os
import re
import tempfile
import time
from pathlib import Path
from unittest import mock

import pytest
from fastapi import HTTPException

_tmp_data = Path(tempfile.mkdtemp(prefix="odysseus-long-chat-dos-"))
os.environ.setdefault("DATA_DIR", str(_tmp_data))
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_tmp_data / 'app.db'}")


def _make_history(n: int, chars_per_msg: int = 2000):
    msgs = [{"role": "system", "content": "You are a helpful assistant."}]
    body = ("The quick brown fox jumps over the lazy dog. " * ((chars_per_msg // 45) + 1))[:chars_per_msg]
    for i in range(n):
        role = "user" if i % 2 == 0 else "assistant"
        msgs.append({"role": role, "content": f"Turn {i}: {body}"})
    msgs.append({"role": "user", "content": "Final question: summarize."})
    return msgs


def test_trim_for_context_scales_linearly_on_long_chats():
    from src.context_compactor import trim_for_context
    from src.model_context import estimate_tokens

    msgs_2000 = _make_history(2000, chars_per_msg=2000)
    t0 = time.perf_counter()
    trimmed = trim_for_context(msgs_2000, context_length=8192, reserve_tokens=512)
    elapsed = time.perf_counter() - t0

    assert elapsed < 0.5, f"trim_for_context(2000 msgs) regressed to superlinear: {elapsed:.3f}s"
    assert estimate_tokens(trimmed) <= 8192 - 512
    assert trimmed[0]["role"] == "system"
    assert trimmed[-1]["content"] == "Final question: summarize."


def test_trim_for_context_extra_system_budget_exact():
    from src.context_compactor import trim_for_context
    from src.model_context import estimate_tokens

    msgs = [
        {"role": "system", "content": "Base prompt."},
        {"role": "system", "content": "Extra 1 " + ("a" * 400)},
        {"role": "system", "content": "Extra 2 " + ("b" * 400)},
        {"role": "system", "content": "Extra 3 " + ("c" * 4000)},
        {"role": "user", "content": "Hello"},
    ]
    trimmed = trim_for_context(msgs, context_length=1200, reserve_tokens=512)
    contents = [m["content"] for m in trimmed]
    assert "Base prompt." in contents
    assert any(c.startswith("Extra 1") for c in contents)
    assert any(c.startswith("Extra 2") for c in contents)
    assert not any(c.startswith("Extra 3") for c in contents)
    assert estimate_tokens(trimmed) <= 1200 - 512


def test_maybe_compact_deterministic_scales_linearly():
    from src.context_compactor import maybe_compact

    class _DummySession:
        history = []

    msgs = _make_history(1000, chars_per_msg=2000)
    t0 = time.perf_counter()
    compacted, ctx_len, changed = asyncio.run(
        maybe_compact(
            _DummySession(),
            "http://localhost:11434/v1",
            "test-model",
            msgs,
            deterministic=True,
            context_length=8192,
        )
    )
    elapsed = time.perf_counter() - t0
    assert changed is True
    assert ctx_len == 8192
    assert len(compacted) < len(msgs)
    assert elapsed < 0.5, f"maybe_compact(1000 msgs) too slow: {elapsed:.3f}s"


@pytest.mark.asyncio
async def test_chat_stream_rejects_oversized_message_before_intent_regexes():
    from routes.chat_routes import setup_chat_routes

    router = setup_chat_routes(
        session_manager=mock.MagicMock(),
        chat_handler=mock.MagicMock(),
        chat_processor=mock.MagicMock(),
        memory_manager=mock.MagicMock(),
        research_handler=mock.MagicMock(),
        upload_handler=mock.MagicMock(),
        webhook_manager=mock.MagicMock(),
    )
    chat_stream = next(
        r.endpoint
        for r in router.routes
        if r.path == "/api/chat_stream" and "POST" in getattr(r, "methods", set())
    )

    oversized = "agent unsubscribe " * 4000  # 72,000 chars (> 50,000 limit)

    class _FakeState:
        api_token_scopes = None

    class _FakeReq:
        headers = {"content-type": "multipart/form-data"}
        state = _FakeState()

        async def form(self):
            return {"message": oversized, "session": "s1"}

    with mock.patch("routes.chat_routes._classify_tool_intent") as classify_mock:
        t0 = time.perf_counter()
        with pytest.raises(HTTPException) as exc_info:
            await chat_stream(_FakeReq())
        elapsed = time.perf_counter() - t0

    assert exc_info.value.status_code == 400
    assert "maximum length" in str(exc_info.value.detail).lower()
    classify_mock.assert_not_called()
    assert elapsed < 0.1, f"oversized /api/chat_stream took too long before rejection: {elapsed:.3f}s"


@pytest.mark.parametrize(("content", "display"), [
    (None, None),
    ({"role": "user"}, {"role": "user"}),
    ("  ordinary  text  ", "ordinary  text"),
    (" before \n<LOCAL_CONTEXT mode='tui'>a\nb</local_context> \tafter ", "beforeafter"),
    ("a<local_context>x</local_context> b <local_context>y</LOCAL_CONTEXT>c", "abc"),
    ("<local_context>only metadata</local_context>", ""),
    (" <local_context_extra>note</local_context> ", "<local_context_extra>note</local_context>"),
    (" first <local_context>unfinished ", "first <local_context>unfinished"),
    (" a <local_context>done</local_context> b <local_context", "ab <local_context"),
])
def test_tui_context_stripping_preserves_the_visible_message(content, display):
    from routes.chat_helpers import strip_tui_local_context

    assert strip_tui_local_context(content) == display


def test_tui_context_stripping_handles_long_pasted_whitespace():
    from routes.chat_helpers import strip_tui_local_context

    message = "first page" + "\n" * 32_000 + "last page"
    start = time.thread_time()
    assert strip_tui_local_context(message) == message
    assert time.thread_time() - start < 0.5


def test_agent_unsubscribe_intent_check_is_linear():
    # Verify routes/chat_routes.py no longer uses the quadratic DOTALL regex
    src = Path(__file__).resolve().parent.parent / "routes" / "chat_routes.py"
    text = src.read_text(encoding="utf-8")
    assert r'r"\bagent\s+unsubscribe\b.*\bhttps?://"' not in text

    payload = "agent unsubscribe " * 3000  # 54,000 chars, no URL
    t0 = time.perf_counter()
    m = re.search(r"\bagent\s+unsubscribe\b", payload)
    matched = bool(m and re.search(r"\bhttps?://", payload[m.end():]))
    elapsed = time.perf_counter() - t0
    assert matched is False
    assert elapsed < 0.02

    pos_payload = "Please agent unsubscribe from newsletter\nhttps://example.com/unsub"
    m2 = re.search(r"\bagent\s+unsubscribe\b", pos_payload)
    assert bool(m2 and re.search(r"\bhttps?://", pos_payload[m2.end():])) is True
