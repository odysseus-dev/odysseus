import json
import pytest
from src.agent_tools.web_tools import YouTubeTool
@pytest.mark.asyncio
@pytest.mark.parametrize('target', [
    'https://www.youtube.com/watch?v=example_last_vlog',
    'https://www.youtube.com/watch?v=abcdefghijkEXTRA',
    'https://www.youtube.com/@creator/videos',
    'https://notyoutube.example/watch?v=abcdefghijk',
    'invented_title',
])
async def test_invalid_target_rejected_before_network(monkeypatch, target):
    async def unexpected(*args, **kwargs):
        pytest.fail('Invalid target must not reach retrieval')
    monkeypatch.setattr(YouTubeTool, '_comments_from_data_api', unexpected)
    result = await YouTubeTool().execute(json.dumps({'action': 'comments', 'video_url': target}), {})
    assert result['exit_code'] == 1
    assert result['failure_kind'] == 'invalid_target'
    assert 'actual video URL' in result['error']


@pytest.mark.asyncio
@pytest.mark.parametrize('target', ['abcdefghijk',
    'https://www.youtube.com/watch?v=abcdefghijk&t=42',
    'https://youtu.be/abcdefghijk', 'https://www.youtube.com/shorts/abcdefghijk'])
async def test_valid_targets_reach_retrieval(monkeypatch, target):
    seen = []
    async def metadata(self, url):
        seen.append(url)
        return {'output': 'fixture', 'exit_code': 0}
    monkeypatch.setattr(YouTubeTool, '_metadata', metadata)
    result = await YouTubeTool().execute(json.dumps({'action': 'metadata', 'video_url': target}), {})
    assert result['exit_code'] == 0 and len(seen) == 1


@pytest.mark.asyncio
async def test_comment_failure_distinguishes_retrieval_from_invalid_target(monkeypatch):
    import services.youtube.youtube_handler as handler
    async def unavailable(*args, **kwargs):
        return {'success': False, 'error': 'Fixture transport unavailable'}
    monkeypatch.setattr(YouTubeTool, '_comments_from_data_api', unavailable)
    monkeypatch.setattr(handler, 'fetch_youtube_comments', unavailable)
    result = await YouTubeTool().execute(json.dumps({
        'action': 'comments', 'video_id': 'abcdefghijk'}), {})
    assert result['failure_kind'] == 'comments_unavailable'
    assert result['video_url'] == 'https://www.youtube.com/watch?v=abcdefghijk'
    assert result['exit_code'] == 1


@pytest.mark.parametrize("action, field", [
    ("latest_channel_video", "channel_url"), ("latest_channel_video", "url"), ("latest_channel_video", "handle"),
    ("metadata", "channel_url"), ("metadata", "handle")])
@pytest.mark.parametrize("address", [
    "https://example.com/feed", "http://127.0.0.1:8000/", "HTTP://127.0.0.1/",
    "http://[::1]/", "https://notyoutube.com/@creator",
    "https://youtube.com.example.com/@creator", "https://www.youtube.com@example.com/@creator",
    "https://example.com/?x=https://www.youtube.com/@creator/videos"])
async def test_a_channel_on_another_host_is_refused_before_any_request(monkeypatch, action, field, address):
    async def unexpected(*_args, **_kwargs):
        pytest.fail("no request may go out")

    monkeypatch.setattr(YouTubeTool, "_ytdlp_json", unexpected)
    result = await YouTubeTool().execute(json.dumps({"action": action, field: address}), {})
    assert result["exit_code"] == 1
    assert result["error"] == "youtube_tool latest_channel_video: channel_url has to be on youtube.com"


@pytest.mark.parametrize("channel, opened", [
    ("@creator", "https://www.youtube.com/@creator/videos"),
    ("c/creator", "https://www.youtube.com/c/creator/videos"),
    ("https://youtube.com/@creator", "https://youtube.com/@creator/videos"),
    ("https://M.YouTube.com/@creator/videos", "https://m.youtube.com/@creator/videos"),
    ("https://music.youtube.com/channel/abc/", "https://music.youtube.com/channel/abc/videos")])
async def test_a_channel_on_youtube_is_opened(monkeypatch, channel, opened):
    seen = []

    async def entries(_self, url, **_kwargs):
        seen.append(url)
        return {"success": True, "data": {"entries": [{"id": "abcdefghijk", "title": "Fixture"}]}}

    monkeypatch.setattr(YouTubeTool, "_ytdlp_json", entries)
    result = await YouTubeTool().execute(json.dumps({"action": "latest_channel_video", "channel_url": channel}), {})
    assert result["exit_code"] == 0
    assert seen == [opened]


async def test_non_handle_bare_text_does_not_open_arbitrary_youtube_path_directly(monkeypatch):
    seen = []

    async def entries(_self, url, **_kwargs):
        seen.append(url)
        return {"success": True, "data": {"entries": [{"id": "abcdefghijk", "title": "Fixture"}]}}

    monkeypatch.setattr(YouTubeTool, "_ytdlp_json", entries)
    result = await YouTubeTool().execute(
        json.dumps({"action": "latest_channel_video", "channel_url": "example.com/feed"}),
        {},
    )
    assert result["exit_code"] == 1
    assert seen == ["ytsearch10:example.com/feed official YouTube channel"]
