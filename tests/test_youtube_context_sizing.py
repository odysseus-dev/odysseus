"""Tests for context-aware sizing of pasted YouTube transcripts and comments."""

from types import SimpleNamespace
import re
import pytest

from core.models import ChatMessage, Session
from services.youtube import youtube_handler
from services.youtube.youtube_handler import (
    DEFAULT_COMMENTS_MAX_CHARS,
    DEFAULT_TRANSCRIPT_MAX_CHARS,
    build_youtube_context_messages,
    compute_youtube_token_budget,
    extract_transcript_async,
    format_comments_for_context,
    format_transcript_for_context,
)
from src.agent_tools.web_tools import YouTubeTool
from src.chat_handler import ChatHandler
from src.context_compactor import trim_for_context
from src.model_context import DEFAULT_CONTEXT, estimate_tokens
from src.prompt_security import UNTRUSTED_CONTEXT_POLICY, untrusted_context_message


def _make_transcript(video_id: str = "abcdefghijk", num_segments: int = 1704, words_per_seg: int = 5) -> dict:
    """Build a realistic multi-segment transcript (default ~1 hour, ~73k chars timestamped)."""
    segments = [
        {
            "timestamp": f"{(i * 2) // 60:02d}:{(i * 2) % 60:02d}",
            "start": float(i * 2),
            "duration": 2.0,
            "text": f"seg{i:04d} " + " ".join(f"word{w}" for w in range(words_per_seg)),
        }
        for i in range(num_segments)
    ]
    full_text = " ".join(s["text"] for s in segments)
    return {
        "success": True,
        "video_id": video_id,
        "language": "en",
        "is_generated": False,
        "transcript": full_text,
        "segments": segments,
    }


def _make_comments(count: int = 20, chars_each: int = 180) -> dict:
    return {
        "success": True,
        "title": "Long Engineering Talk",
        "channel": "Systems Channel",
        "count": count,
        "comments": [
            {
                "author": f"viewer_{i}",
                "likes": 1000 - i * 20,
                "text": f"Comment {i}: " + ("great explanation " * max(1, chars_each // 18)),
            }
            for i in range(count)
        ],
    }


def _make_chat_handler() -> ChatHandler:
    return ChatHandler(
        session_manager=None,
        memory_manager=None,
        chat_processor=None,
        research_handler=None,
        preset_manager=None,
        upload_handler=None,
    )


def _assemble_and_trim(
    *,
    system_prompt: str,
    youtube_items: list[str],
    history: list[dict],
    user_message: str,
    context_length: int,
    reserve_tokens: int = 512,
) -> list[dict]:
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "system", "content": UNTRUSTED_CONTEXT_POLICY},
    ]
    for item in youtube_items:
        messages.append(untrusted_context_message("youtube transcript", item))
    messages.extend(history)
    messages.append({"role": "user", "content": user_message})
    return trim_for_context(messages, context_length=context_length, reserve_tokens=reserve_tokens)


def _has_transcript_for(messages: list[dict], video_id: str) -> bool:
    return any(
        (m.get("metadata") or {}).get("source") == "youtube transcript"
        and f"Video ID: {video_id}" in str(m.get("content", ""))
        for m in messages
    )


def _system_prompt_intact(messages: list[dict], system_prompt: str) -> bool:
    return any(
        m.get("role") == "system"
        and m.get("content") == system_prompt
        and "[System prompt truncated" not in str(m.get("content", ""))
        for m in messages
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("context_length", [8192, 16384, 65536, 200000])
async def test_pasted_transcript_scales_across_context_sizes_and_survives_trim(
    monkeypatch, context_length
):
    """Across 8k, 16k, 64k, and 200k windows, transcript + full system prompt survive trim_for_context."""
    system_prompt = "You are Odysseus. " + ("Detailed system guidance. " * 200)
    assert len(system_prompt) > 4000  # Exceeds trim_for_context's 2000-char truncation threshold

    transcript_data = _make_transcript("abcdefghijk", num_segments=1704)
    comments_data = _make_comments(count=15)

    async def fake_transcript(url, vid, **_kwargs):
        return transcript_data

    async def fake_comments(vid, **_kwargs):
        return comments_data

    monkeypatch.setattr("src.chat_handler.extract_transcript_async", fake_transcript)
    monkeypatch.setattr("src.chat_handler.fetch_youtube_comments", fake_comments)
    monkeypatch.setattr(
        "src.chat_handler.get_context_length_known",
        lambda _ep, _model: (context_length, True),
    )

    sess = Session(
        id="s-ctx",
        name="Test",
        endpoint_url="http://127.0.0.1:8090/v1",
        model="local-model",
    )
    sess.history.append(ChatMessage("user", "Hello there"))
    sess.history.append(ChatMessage("assistant", "Hi! How can I help?"))

    handler = _make_chat_handler()
    msg = "Summarize https://www.youtube.com/watch?v=abcdefghijk"
    _enh, _uc, _txt, yt_items, _meta = await handler.preprocess_message(
        msg,
        [],
        sess,
        system_prompt=system_prompt,
    )

    transcript_blocks = [x for x in yt_items if "[YOUTUBE VIDEO TRANSCRIPT]" in x]
    assert len(transcript_blocks) == 1
    tb = transcript_blocks[0]

    trimmed = _assemble_and_trim(
        system_prompt=system_prompt,
        youtube_items=yt_items,
        history=sess.get_context_messages(),
        user_message=msg,
        context_length=context_length,
    )

    assert _system_prompt_intact(trimmed, system_prompt)
    assert _has_transcript_for(trimmed, "abcdefghijk")
    assert estimate_tokens(trimmed) <= context_length - 512

    if context_length in (65536, 200000):
        # 64k and 200k windows fit the entire ~73k timestamped transcript without truncation.
        assert "Timestamped Transcript:" in tb
        assert "Transcript truncated" not in tb
        assert "seg1703" in tb
    else:
        # 8k and 16k windows must cut the 1-hour transcript and guide youtube_tool continuation.
        assert "Transcript truncated:" in tb
        assert "youtube_tool" in tb
        assert 'video_id="abcdefghijk"' in tb


@pytest.mark.asyncio
async def test_larger_context_gets_more_transcript_than_smaller_context(monkeypatch):
    """Transcript budget grows monotonically from 8k -> 16k -> 64k -> 200k."""
    system_prompt = "You are Odysseus. " + ("Guidance. " * 150)
    # Very long transcript (~360k chars) so 8k, 16k, 64k, and 200k are all distinct.
    transcript_data = _make_transcript("longvid1234", num_segments=8500, words_per_seg=7)
    empty_comments = {"success": False, "comments": [], "error": "none"}

    async def fake_transcript(url, vid, **_kwargs):
        return transcript_data

    async def fake_comments(vid, **_kwargs):
        return empty_comments

    monkeypatch.setattr("src.chat_handler.extract_transcript_async", fake_transcript)
    monkeypatch.setattr("src.chat_handler.fetch_youtube_comments", fake_comments)

    lengths = {}
    handler = _make_chat_handler()
    msg = "Watch https://youtu.be/longvid1234"
    for ctx_size in (8192, 16384, 65536, 200000):
        monkeypatch.setattr(
            "src.chat_handler.get_context_length_known",
            lambda _ep, _m, c=ctx_size: (c, True),
        )
        sess = Session(id=f"s-{ctx_size}", name="t", endpoint_url="http://localhost:8090/v1", model="m")
        _, _, _, yt_items, _ = await handler.preprocess_message(
            msg, [], sess, system_prompt=system_prompt
        )
        tb = next(x for x in yt_items if "[YOUTUBE VIDEO TRANSCRIPT]" in x)
        lengths[ctx_size] = len(tb)

    assert lengths[8192] < lengths[16384] < lengths[65536] < lengths[200000]
    assert lengths[16384] > DEFAULT_TRANSCRIPT_MAX_CHARS
    assert lengths[65536] > 60000
    assert lengths[200000] > 200000


@pytest.mark.asyncio
async def test_unknown_context_size_keeps_8000_char_limit_and_survives_trim(monkeypatch):
    """When context size is unknown, do not trust DEFAULT_CONTEXT; keep the 8,000-char limit."""
    system_prompt = "You are Odysseus. " + ("System prompt line. " * 200)
    transcript_data = _make_transcript("unknown1234", num_segments=1704)
    comments_data = _make_comments(count=15)

    async def fake_transcript(url, vid, **_kwargs):
        return transcript_data

    async def fake_comments(vid, **_kwargs):
        return comments_data

    monkeypatch.setattr("src.chat_handler.extract_transcript_async", fake_transcript)
    monkeypatch.setattr("src.chat_handler.fetch_youtube_comments", fake_comments)
    monkeypatch.setattr(
        "src.chat_handler.get_context_length_known",
        lambda _ep, _model: (DEFAULT_CONTEXT, False),
    )

    sess = Session(id="s-unk", name="t", endpoint_url="http://example.invalid/v1", model="mystery-model")
    handler = _make_chat_handler()
    msg = "Check https://youtu.be/unknown1234"
    _, _, _, yt_items, _ = await handler.preprocess_message(
        msg, [], sess, system_prompt=system_prompt
    )

    tb = next(x for x in yt_items if "[YOUTUBE VIDEO TRANSCRIPT]" in x)
    assert len(tb) <= DEFAULT_TRANSCRIPT_MAX_CHARS
    assert "Transcript truncated:" in tb
    assert "youtube_tool" in tb

    # Survives trim_for_context on both DEFAULT_CONTEXT (128k) and a conservative 16k window.
    for window in (16384, DEFAULT_CONTEXT):
        trimmed = _assemble_and_trim(
            system_prompt=system_prompt,
            youtube_items=yt_items,
            history=[],
            user_message=msg,
            context_length=window,
        )
        assert _system_prompt_intact(trimmed, system_prompt)
        assert _has_transcript_for(trimmed, "unknown1234")


@pytest.mark.asyncio
@pytest.mark.parametrize("history_turns", [16, 22])
async def test_long_history_shrinks_transcript_and_survives_trim(monkeypatch, history_turns):
    """A long conversation history leaves less room, shrinking the transcript so both survive trim_for_context."""
    system_prompt = "You are Odysseus. " + ("System rules. " * 200)
    transcript_data = _make_transcript("histvid1234", num_segments=1704)
    comments_data = _make_comments(count=15)

    async def fake_transcript(url, vid, **_kwargs):
        return transcript_data

    async def fake_comments(vid, **_kwargs):
        return comments_data

    monkeypatch.setattr("src.chat_handler.extract_transcript_async", fake_transcript)
    monkeypatch.setattr("src.chat_handler.fetch_youtube_comments", fake_comments)
    monkeypatch.setattr(
        "src.chat_handler.get_context_length_known",
        lambda _ep, _model: (16384, True),
    )

    handler = _make_chat_handler()
    msg = "Now analyze https://youtu.be/histvid1234"

    # Baseline on an empty session.
    empty_sess = Session(id="s-empty", name="t", endpoint_url="http://127.0.0.1:8090/v1", model="ajax")
    _, _, _, empty_yt, _ = await handler.preprocess_message(
        msg, [], empty_sess, system_prompt=system_prompt
    )
    empty_tb = next(x for x in empty_yt if "[YOUTUBE VIDEO TRANSCRIPT]" in x)

    # Long-history session (~9k to ~13k tokens of prior turns on a 16k model).
    long_sess = Session(id="s-long", name="t", endpoint_url="http://127.0.0.1:8090/v1", model="ajax")
    for idx in range(history_turns):
        long_sess.history.append(
            ChatMessage("user", f"Turn {idx} question: " + ("context detail " * 60))
        )
        long_sess.history.append(
            ChatMessage("assistant", f"Turn {idx} answer: " + ("analysis point " * 60))
        )

    _, _, _, long_yt, _ = await handler.preprocess_message(
        msg, [], long_sess, system_prompt=system_prompt
    )
    long_tb = next(x for x in long_yt if "[YOUTUBE VIDEO TRANSCRIPT]" in x)

    assert len(long_tb) < len(empty_tb)
    assert "youtube_tool" in long_tb

    trimmed = _assemble_and_trim(
        system_prompt=system_prompt,
        youtube_items=long_yt,
        history=long_sess.get_context_messages(),
        user_message=msg,
        context_length=16384,
    )
    assert _system_prompt_intact(trimmed, system_prompt)
    assert _has_transcript_for(trimmed, "histvid1234")
    assert estimate_tokens(trimmed) <= 16384 - 512


@pytest.mark.asyncio
@pytest.mark.parametrize("context_length,known", [(8192, True), (16384, True), (DEFAULT_CONTEXT, False)])
async def test_two_links_and_comments_share_budget_and_survive_trim(
    monkeypatch, context_length, known
):
    """Two pasted YouTube links plus their comments share one budget and both survive trim_for_context."""
    system_prompt = "You are Odysseus. " + ("System policy and behavior. " * 200)
    transcripts = {
        "videoaaaaaa": _make_transcript("videoaaaaaa", num_segments=1500),
        "videobbbbbb": _make_transcript("videobbbbbb", num_segments=1500),
    }
    comments = {
        "videoaaaaaa": _make_comments(count=15),
        "videobbbbbb": _make_comments(count=15),
    }

    async def fake_transcript(url, vid, **_kwargs):
        return transcripts[vid]

    async def fake_comments(vid, **_kwargs):
        return comments[vid]

    monkeypatch.setattr("src.chat_handler.extract_transcript_async", fake_transcript)
    monkeypatch.setattr("src.chat_handler.fetch_youtube_comments", fake_comments)
    monkeypatch.setattr(
        "src.chat_handler.get_context_length_known",
        lambda _ep, _model: (context_length, known),
    )

    sess = Session(id="s-two", name="t", endpoint_url="http://127.0.0.1:8090/v1", model="m")
    handler = _make_chat_handler()
    msg = (
        "Compare https://www.youtube.com/watch?v=videoaaaaaa "
        "and https://youtu.be/videobbbbbb"
    )
    _, _, _, yt_items, _ = await handler.preprocess_message(
        msg, [], sess, system_prompt=system_prompt
    )

    t_blocks = [x for x in yt_items if "[YOUTUBE VIDEO TRANSCRIPT]" in x]
    assert len(t_blocks) == 2

    if not known:
        assert sum(len(b) for b in t_blocks) <= DEFAULT_TRANSCRIPT_MAX_CHARS

    trimmed = _assemble_and_trim(
        system_prompt=system_prompt,
        youtube_items=yt_items,
        history=[],
        user_message=msg,
        context_length=16384 if not known else context_length,
    )
    assert _system_prompt_intact(trimmed, system_prompt)
    assert _has_transcript_for(trimmed, "videoaaaaaa")
    assert _has_transcript_for(trimmed, "videobbbbbb")
    assert estimate_tokens(trimmed) <= (16384 if not known else context_length) - 512


def test_two_links_waterfill_gives_unused_room_from_short_video_to_long_video():
    """A short video should not waste budget that a second longer video can use."""
    short_vid = _make_transcript("short111111", num_segments=4, words_per_seg=4)
    long_vid = _make_transcript("long2222222", num_segments=1200)
    no_comments = {"success": False, "comments": [], "error": "none"}

    entries = [
        {
            "url": "https://youtu.be/short111111",
            "video_id": "short111111",
            "transcript_data": short_vid,
            "comments_data": no_comments,
            "title": "Short",
            "channel": "Ch",
        },
        {
            "url": "https://youtu.be/long2222222",
            "video_id": "long2222222",
            "transcript_data": long_vid,
            "comments_data": no_comments,
            "title": "Long",
            "channel": "Ch",
        },
    ]

    mixed = build_youtube_context_messages(
        entries, context_length=16384, context_known=True, used_tokens=1500
    )
    two_long = build_youtube_context_messages(
        [
            {**entries[0], "transcript_data": _make_transcript("long1111111", num_segments=1200)},
            entries[1],
        ],
        context_length=16384,
        context_known=True,
        used_tokens=1500,
    )

    mixed_blocks = [x for x in mixed if "[YOUTUBE VIDEO TRANSCRIPT]" in x]
    two_long_blocks = [x for x in two_long if "[YOUTUBE VIDEO TRANSCRIPT]" in x]
    assert "Transcript truncated" not in mixed_blocks[0]
    assert len(mixed_blocks[1]) > len(two_long_blocks[1]) * 1.4


def test_truncation_notice_offset_aligns_with_youtube_tool_pagination():
    """The offset advertised in the truncation notice resumes at the exact next segment in youtube_tool."""
    data = _make_transcript("offset12345", num_segments=300)
    url = "https://www.youtube.com/watch?v=offset12345"

    formatted = format_transcript_for_context(data, url, max_chars=2500)
    assert len(formatted) <= 2500
    assert "Transcript truncated:" in formatted

    match = re.search(
        r'youtube_tool with action="transcript", video_id="offset12345", offset=(\d+) to read more',
        formatted,
    )
    assert match, f"Missing youtube_tool continuation notice in:\n{formatted}"
    next_offset = int(match.group(1))
    assert next_offset > 0

    # Find the last segment included in the pasted transcript.
    included_ids = [int(x) for x in re.findall(r"seg(\d{4})", formatted)]
    assert included_ids
    last_included = included_ids[-1]
    expected_next_seg = f"seg{last_included + 1:04d}"
    assert expected_next_seg not in formatted

    # Continuing with YouTubeTool at next_offset starts immediately on expected_next_seg.
    page = YouTubeTool()._format_transcript(data, url, offset=next_offset, max_chars=2000)
    body = re.split(r"Transcript characters: .*\n", page, maxsplit=1)[1]
    assert expected_next_seg in body.splitlines()[0]


def test_format_transcript_timestamp_to_plain_switch_follows_budget():
    """Timestamps stay when they fit the budget, drop to full plain text when only plain fits."""
    data = _make_transcript("switch12345", num_segments=300, words_per_seg=6)
    url = "https://youtu.be/switch12345"

    full_ts = format_transcript_for_context(data, url, max_chars=10**6)
    assert "Timestamped Transcript:" in full_ts
    assert len(full_ts) > 12000  # Larger than the old hardcoded 12,000 switch

    # Budget large enough for full timestamped (> 12,000 chars) keeps timestamps.
    kept_ts = format_transcript_for_context(data, url, max_chars=len(full_ts) + 100)
    assert "Timestamped Transcript:" in kept_ts
    assert "Transcript truncated" not in kept_ts

    # Budget smaller than timestamped but large enough for full plain text keeps full plain text.
    plain_only_len = len(
        format_transcript_for_context(
            {**data, "segments": []}, url, max_chars=10**6
        )
    )
    assert plain_only_len < len(full_ts)
    mid_budget = (plain_only_len + len(full_ts)) // 2
    plain_fit = format_transcript_for_context(data, url, max_chars=mid_budget)
    assert "Timestamped Transcript:" not in plain_fit
    assert "Transcript:\n" in plain_fit
    assert "Transcript truncated" not in plain_fit
    assert "seg0299" in plain_fit


@pytest.mark.asyncio
async def test_dense_unicode_transcript_respects_token_budget_and_survives_trim(monkeypatch):
    """CJK/dense Unicode text counts ~1 token/char and must still fit within trim_for_context."""
    system_prompt = "You are Odysseus. " + ("System rules. " * 200)
    cjk_segments = [
        {
            "timestamp": f"{i // 60:02d}:{i % 60:02d}",
            "start": float(i),
            "duration": 1.0,
            "text": f"段落{i:04d}：" + ("日本語のテスト文字" * 8),
        }
        for i in range(400)
    ]
    cjk_data = {
        "success": True,
        "video_id": "cjkvideo123",
        "language": "ja",
        "is_generated": False,
        "transcript": " ".join(s["text"] for s in cjk_segments),
        "segments": cjk_segments,
    }

    async def fake_transcript(url, vid, **_kwargs):
        return cjk_data

    async def fake_comments(vid, **_kwargs):
        return {"success": False, "comments": [], "error": "none"}

    monkeypatch.setattr("src.chat_handler.extract_transcript_async", fake_transcript)
    monkeypatch.setattr("src.chat_handler.fetch_youtube_comments", fake_comments)
    monkeypatch.setattr(
        "src.chat_handler.get_context_length_known",
        lambda _ep, _model: (8192, True),
    )

    sess = Session(id="s-cjk", name="t", endpoint_url="http://127.0.0.1:8090/v1", model="local")
    handler = _make_chat_handler()
    msg = "要約して https://youtu.be/cjkvideo123"
    _, _, _, yt_items, _ = await handler.preprocess_message(
        msg, [], sess, system_prompt=system_prompt
    )

    trimmed = _assemble_and_trim(
        system_prompt=system_prompt,
        youtube_items=yt_items,
        history=[],
        user_message=msg,
        context_length=8192,
    )
    assert _system_prompt_intact(trimmed, system_prompt)
    assert _has_transcript_for(trimmed, "cjkvideo123")
    assert estimate_tokens(trimmed) <= 8192 - 512


@pytest.mark.asyncio
async def test_extract_transcript_async_returns_full_transcript_by_default(monkeypatch):
    """extract_transcript_async must not hard-truncate at 8,000 chars unless max_len is passed."""
    snippets = [
        SimpleNamespace(text=f"chunk{i:04d} " + ("spoken " * 10), start=float(i * 3), duration=3.0)
        for i in range(400)
    ]

    class _FakeApi:
        def fetch(self, video_id):
            assert video_id == "fullvid1234"
            return snippets

    monkeypatch.setattr(youtube_handler, "YOUTUBE_AVAILABLE", True)
    monkeypatch.setattr(youtube_handler, "YouTubeTranscriptApi", _FakeApi)

    full = await extract_transcript_async("https://youtu.be/fullvid1234", "fullvid1234")
    assert full["success"] is True
    assert len(full["transcript"]) > 25000
    assert "[transcript truncated]" not in full["transcript"]

    capped = await extract_transcript_async(
        "https://youtu.be/fullvid1234", "fullvid1234", max_len=500
    )
    assert capped["success"] is True
    assert capped["transcript"].endswith("... [transcript truncated]")
    assert len(capped["transcript"]) <= 500 + len("... [transcript truncated]")


def test_negative_and_boundary_inputs():
    """Invalid/boundary budget inputs must behave safely without raising."""
    assert compute_youtube_token_budget(16384, 0, context_known=False) is None
    assert compute_youtube_token_budget(0, 0, context_known=True) is None
    assert compute_youtube_token_budget(-1000, 0, context_known=True) is None
    assert compute_youtube_token_budget(16384, 50000, context_known=True) == 0

    # Tiny token budget still returns a compact youtube_tool stub without crashing.
    data = _make_transcript("tiny1234567", num_segments=50)
    tiny = format_transcript_for_context(data, "https://youtu.be/tiny1234567", max_tokens=20)
    assert "[YOUTUBE VIDEO TRANSCRIPT]" in tiny
    assert "youtube_tool" in tiny

    # Comments omit cleanly when token budget cannot even hold the header.
    comments = _make_comments(count=5)
    assert format_comments_for_context(comments, "https://youtu.be/tiny1234567", max_tokens=5) == ""
    assert format_comments_for_context(comments, "https://youtu.be/tiny1234567", max_chars=DEFAULT_COMMENTS_MAX_CHARS)


@pytest.mark.asyncio
async def test_build_chat_context_end_to_end_preserves_system_prompt_and_transcript(monkeypatch):
    """Full build_chat_context path passes preset system prompt + resolution and survives trim_for_context."""
    from routes import chat_helpers
    from src.agent_runtime.context_resolution import ContextEvidence, ContextResolution

    system_prompt = "You are Ajax. " + ("Core persona instructions. " * 220)
    transcript_data = _make_transcript("e2evid12345", num_segments=1704)
    comments_data = _make_comments(count=10)

    async def fake_transcript(url, vid, **_kwargs):
        return transcript_data

    async def fake_comments(vid, **_kwargs):
        return comments_data

    monkeypatch.setattr("src.chat_handler.extract_transcript_async", fake_transcript)
    monkeypatch.setattr("src.chat_handler.fetch_youtube_comments", fake_comments)
    monkeypatch.setattr(chat_helpers, "effective_user", lambda _req: "alice")
    monkeypatch.setattr(chat_helpers, "load_prefs_for_user", lambda _u: {"memory_enabled": False, "skills_enabled": False})
    monkeypatch.setattr(chat_helpers, "add_user_message", lambda sess, _ch, pre, **_kw: sess.history.append(ChatMessage("user", pre.user_content)))
    monkeypatch.setattr(chat_helpers, "fire_message_event", lambda *a, **k: None)
    monkeypatch.setattr(chat_helpers, "_normalize_model_id_from_cache", lambda _s: None)
    monkeypatch.setattr(chat_helpers, "normalize_model_id", lambda *_a, **_k: None)

    preset_mgr = SimpleNamespace(
        presets={"p1": {"system_prompt": system_prompt, "temperature": 0.5, "max_tokens": 2048}}
    )
    chat_handler = ChatHandler(None, None, None, None, preset_mgr, None)

    class _Processor:
        _last_used_memories = []

        def build_context_preface(self, *, preset_system_prompt=None, **_kwargs):
            preface = []
            if preset_system_prompt:
                preface.append({"role": "system", "content": preset_system_prompt})
            preface.append({"role": "system", "content": UNTRUSTED_CONTEXT_POLICY})
            return preface, [], []

    sess = Session(id="s-e2e", name="E2E", endpoint_url="http://127.0.0.1:8090/v1", model="ajax")
    resolution = ContextResolution(
        effective=16384,
        evidence=ContextEvidence.RUNTIME_CONFIRMED,
        source="llama.cpp /slots",
    )

    ctx = await chat_helpers.build_chat_context(
        sess=sess,
        request=SimpleNamespace(),
        chat_handler=chat_handler,
        chat_processor=_Processor(),
        message="Summarize https://youtu.be/e2evid12345",
        session_id="s-e2e",
        preset_id="p1",
        use_web=False,
        use_rag=False,
        context_resolution=resolution,
    )

    assert ctx.context_length == 16384
    assert ctx.context_trimmed is False
    assert _system_prompt_intact(ctx.messages, system_prompt)
    assert _has_transcript_for(ctx.messages, "e2evid12345")
    assert estimate_tokens(ctx.messages) <= 16384 - 512
