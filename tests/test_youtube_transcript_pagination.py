"""YouTube transcripts should be paginated instead of hard-truncated."""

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
