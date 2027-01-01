"""YouTube transcripts should be paginated instead of hard-truncated."""

import json
import re

from src.agent_tools.web_tools import YouTubeTool


def _long_transcript():
    segments = [
        {"timestamp": f"{i//60:02d}:{i%60:02d}", "text": f"segment-{i:03d} " + ("words " * 12)}
        for i in range(120)
    ]
    return {"success": True, "video_id": "abcdefghijk", "language": "en", "segments": segments}


def test_transcript_returns_continuation_offset_and_reads_every_chunk():
    tool = YouTubeTool()
    data = _long_transcript()
    first = tool._format_transcript(data, "https://www.youtube.com/watch?v=abcdefghijk", max_chars=1500)
    m = re.search(r"Transcript characters: 0-(\d+) of (\d+)", first)
    assert m and int(m.group(1)) < int(m.group(2))
    assert "transcript continues" in first and f"offset={m.group(1)}" in first

    seen = [first]
    offset = int(m.group(1))
    total = int(m.group(2))
    while offset < total:
        nxt = tool._format_transcript(data, "https://www.youtube.com/watch?v=abcdefghijk", offset=offset, max_chars=1500)
        seen.append(nxt)
        m2 = re.search(r"Transcript characters: (\d+)-(\d+) of (\d+)", nxt)
        assert m2
        offset = int(m2.group(2))
    joined = "\n".join(seen)
    assert "segment-000" in joined and "segment-119" in joined
    assert "segment-000" not in seen[-1]


async def test_every_page_reaches_the_model_whole(monkeypatch):
    """Follow the offsets in the text the agent keeps, not in the raw output."""
    from backend.agent.compact_responses import preview_tool_result_text
    from services.youtube import youtube_handler

    data = _long_transcript()
    data["segments"] = [
        {"timestamp": f"{i//60:02d}:{i%60:02d}", "text": f"segment-{i:04d} some spoken words"}
        for i in range(2000)
    ]

    async def transcript(url, video_id):
        return data

    monkeypatch.setattr(youtube_handler, "init_youtube", lambda: None)
    monkeypatch.setattr(youtube_handler, "extract_transcript_async", transcript)

    body, offset, calls = "", 0, 0
    while offset is not None:
        # An oversized max_chars must not push the page past the cap either.
        args = {"action": "transcript", "video_id": "abcdefghijk", "offset": offset, "max_chars": 50000}
        result = await YouTubeTool().execute(json.dumps(args), {})
        seen = preview_tool_result_text(result, "youtube_tool", args)
        assert "[Tool result truncated" not in seen
        page = seen.split("\n\n[...transcript continues", 1)[0]
        body += re.split(r"Transcript characters: .*\n", page, maxsplit=1)[1]
        following = re.search(r"offset=(\d+) to read more\]$", seen)
        offset = int(following.group(1)) if following else None
        calls += 1
        assert calls < 50

    assert calls > 1
    assert re.findall(r"segment-\d{4}", body) == [f"segment-{i:04d}" for i in range(2000)]


async def test_long_query_url_reconstructs_full_transcript_through_preview(monkeypatch):
    """A watch URL with a long query string must still fit every page within the preview cap."""
    from backend.agent.compact_responses import preview_tool_result_text
    from services.youtube import youtube_handler

    video_id = "abcdefghijk"
    canonical_url = f"https://www.youtube.com/watch?v={video_id}"
    long_url = canonical_url + "&" + ("x" * 1005)
    assert len(long_url) == 1049

    segments = [
        {"timestamp": f"{i//60:02d}:{i%60:02d}", "text": f"segment-{i:04d} some spoken words"}
        for i in range(2000)
    ]
    data = {"success": True, "video_id": video_id, "language": "en", "segments": segments}
    expected_body = "\n".join(f"[{s['timestamp']}] {s['text']}" for s in segments)

    async def transcript(url, vid):
        assert vid == video_id
        return data

    monkeypatch.setattr(youtube_handler, "init_youtube", lambda: None)
    monkeypatch.setattr(youtube_handler, "extract_transcript_async", transcript)

    reconstructed, offset, pages = "", 0, []
    while offset is not None:
        args = {"action": "transcript", "url": long_url, "offset": offset, "max_chars": 50000}
        result = await YouTubeTool().execute(json.dumps(args), {})
        assert result["exit_code"] == 0
        seen = preview_tool_result_text(result, "youtube_tool", args)
        assert "[Tool result truncated" not in seen
        assert len(seen) <= 8000
        assert seen.splitlines()[0] == f"YouTube transcript for {canonical_url}"
        assert "x" * 20 not in seen
        pages.append(seen)

        page = seen.split("\n\n[...transcript continues", 1)[0]
        reconstructed += re.split(r"Transcript characters: .*\n", page, maxsplit=1)[1]
        following = re.search(r"offset=(\d+) to read more\]$", seen)
        offset = int(following.group(1)) if following else None
        assert len(pages) < 50

    assert len(pages) > 1
    assert reconstructed == expected_body
    final_page = pages[-1]
    assert "transcript continues" not in final_page
    assert final_page.endswith(f"[{segments[-1]['timestamp']}] {segments[-1]['text']}")
    final_range = re.search(r"Transcript characters: (\d+)-(\d+) of (\d+)", final_page)
    assert final_range and int(final_range.group(2)) == int(final_range.group(3)) == len(expected_body)


def test_format_transcript_canonicalizes_long_url_directly():
    """Isolated _format_transcript calls also bound the header URL from the validated video ID."""
    from backend.agent.compact_responses import preview_tool_result_text

    video_id = "abcdefghijk"
    canonical_url = f"https://www.youtube.com/watch?v={video_id}"
    long_url = canonical_url + "&" + ("x" * 1005)
    segments = [
        {"timestamp": f"{i//60:02d}:{i%60:02d}", "text": f"segment-{i:04d} some spoken words"}
        for i in range(2000)
    ]
    tool = YouTubeTool()
    for data in (
        {"success": True, "video_id": video_id, "language": "en", "segments": segments},
        {"success": True, "language": "en", "segments": segments},
    ):
        raw = tool._format_transcript(data, long_url)
        seen = preview_tool_result_text(
            {"output": raw, "exit_code": 0}, "youtube_tool", {"action": "transcript", "url": long_url}
        )
        assert "[Tool result truncated" not in seen
        assert len(seen) <= 8000
        assert seen.splitlines()[0] == f"YouTube transcript for {canonical_url}"
        assert f"Video ID: {video_id}" in seen
        assert "offset=7000 to read more]" in seen


async def test_long_query_with_invalid_video_id_still_rejected(monkeypatch):
    """Canonicalization must not relax target validation for invalid video IDs."""
    from services.youtube import youtube_handler

    async def unexpected(*_args, **_kwargs):
        raise AssertionError("extract_transcript_async should not be called for invalid targets")

    monkeypatch.setattr(youtube_handler, "extract_transcript_async", unexpected)
    bad_url = "https://www.youtube.com/watch?v=shortid&" + ("x" * 1005)
    result = await YouTubeTool().execute(json.dumps({"action": "transcript", "url": bad_url}), {})
    assert result["exit_code"] == 1
    assert result["failure_kind"] == "invalid_target"
