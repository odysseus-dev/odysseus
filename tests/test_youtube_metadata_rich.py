import asyncio
import json

from src.agent_tools.web_tools import YouTubeTool


def _sample_metadata():
    return {
        "title": "Deep dive",
        "channel": "Example Channel",
        "uploader_id": "@example",
        "channel_url": "https://www.youtube.com/channel/example",
        "channel_follower_count": 1_234_567,
        "webpage_url": "https://www.youtube.com/watch?v=abcdefghijk",
        "duration": 3725,
        "upload_date": "20261201",
        "view_count": 9_876_543,
        "like_count": 1234,
        "comment_count": 56,
        "categories": ["Education"],
        "tags": ["alpha", "beta"],
        "availability": "public",
        "live_status": "was_live",
        "subtitles": {"en": [], "de": []},
        "automatic_captions": {"en": [], "fr": []},
        "chapters": [
            {"start_time": 0, "title": "Intro"},
            {"start_time": 125, "title": "Main"},
        ],
        "description": "Line one.\nLine two.",
    }


def test_metadata_format_includes_description_chapters_stats_and_captions():
    output = YouTubeTool()._format_metadata(
        _sample_metadata(), "https://www.youtube.com/watch?v=abcdefghijk"
    )

    assert "Channel: Example Channel (@example)" in output
    assert "Subscribers: 1,234,567" in output
    assert "Duration: 1:02:05" in output
    assert "Published: 2026-12-01" in output
    assert "Views: 9,876,543" in output
    assert "Likes: 1,234" in output
    assert "Comments: 56" in output
    assert "Category: Education" in output
    assert "Tags: alpha, beta" in output
    assert "Subtitles: de, en" in output
    assert "Auto captions: en, fr" in output
    assert "Chapters:\n  00:00 Intro\n  02:05 Main" in output
    assert "Description:\nLine one.\nLine two." in output


def test_metadata_format_caps_long_description():
    data = _sample_metadata()
    data["description"] = "x" * 7000

    output = YouTubeTool()._format_metadata(data, "https://www.youtube.com/watch?v=abcdefghijk")

    assert "[description truncated]" in output
    assert len(output) <= 10_000


def test_metadata_action_returns_rich_output(monkeypatch):
    async def _fake_ytdlp_json(self, url, *, timeout):
        assert timeout == 30
        return {"success": True, "data": _sample_metadata()}

    monkeypatch.setattr(YouTubeTool, "_ytdlp_json", _fake_ytdlp_json)

    result = asyncio.run(YouTubeTool().execute(
        json.dumps({"action": "metadata", "url": "https://www.youtube.com/watch?v=abcdefghijk"}),
        {},
    ))

    assert result["exit_code"] == 0
    assert "Description:\nLine one." in result["output"]
    assert "Chapters:" in result["output"]


def test_latest_channel_videos_include_views_duration_and_date(monkeypatch):
    async def _fake_ytdlp_json(self, url, *, timeout, flat_playlist=False, playlist_end=5):
        return {
            "success": True,
            "data": {
                "channel": "Example Channel",
                "entries": [{
                    "id": "vid123",
                    "title": "Latest upload",
                    "duration": 1817,
                    "view_count": 4_500_000,
                    "upload_date": "20261119",
                }],
            },
        }

    monkeypatch.setattr(YouTubeTool, "_ytdlp_json", _fake_ytdlp_json)

    result = asyncio.run(YouTubeTool().execute(
        json.dumps({"action": "latest_channel_video", "channel_url": "https://www.youtube.com/@example", "max_results": 1}),
        {},
    ))

    assert result["exit_code"] == 0
    assert "Channel: Example Channel" in result["output"]
    assert "Duration: 30:17" in result["output"]
    assert "Views: 4,500,000" in result["output"]
    assert "Published: 2026-11-19" in result["output"]
