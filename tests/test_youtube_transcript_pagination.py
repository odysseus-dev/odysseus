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
