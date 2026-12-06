from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _read(rel):
    return (ROOT / rel).read_text()


def test_video_generation_tool_is_wired_everywhere():
    schema = _read("src/tool_schemas.py")
    index = _read("src/tool_index.py")
    execution = _read("src/tool_execution.py")
    policy = _read("src/tool_policy.py")
    security = _read("src/tool_security.py")

    assert '"name": "generate_video"' in schema
    assert '"generate_video":' in index
    assert 'elif tool == "generate_video":' in execution
    assert "do_generate_video(content, owner=owner, session_id=session_id" in execution
    assert "from src.tools.image import do_edit_image, do_generate_video" in _read("src/tool_implementations.py")
    assert '"generate_video"' in policy
    assert '"generate_video"' in security


def test_video_generation_tool_resolves_images_and_forwards_options():
    tools = _read("src/tools/image.py")
    assert "async def do_generate_video(" in tools
    assert "def _resolve_video_source_path(" in tools
    assert 'args.get("duration", 8)' in tools
    assert 'args.get("aspect_ratio")' in tools
    assert 'args.get("resolution")' in tools


def test_video_provider_call_uses_the_xai_videos_api():
    ai = _read("src/ai_interaction.py")
    assert "async def do_generate_video(" in ai
    assert "/videos/generations" in ai
    assert "/videos/{request_id}" in ai
    assert "respect_moderation" in ai
    assert ".mp4" in ai


def test_chat_upload_turns_animation_prompts_into_video_generation():
    routes = _read("routes/chat_routes.py")
    assert "do_generate_video" in routes
    assert "_video_intent" in routes
    assert "generate_video" in routes


def test_chat_renders_mp4_results_as_video_bubbles():
    renderer = _read("static/js/chatRenderer.js")
    assert "export function isVideoMediaSrc(" in renderer
    assert "data:video\\/" in renderer
    assert "document.createElement(isVideo ? 'video' : 'img')" in renderer
    assert "media.controls = true" in renderer


def test_poll_errors_and_moderation_are_reported_instead_of_spinning():
    ai = _read("src/ai_interaction.py")
    assert "if poll.status_code == 202:" in ai
    assert "Video generation failed ({poll.status_code}): {detail}" in ai
    assert "rejected by the provider's " in ai
    assert '"content moderation. Try a different prompt or image."' in ai
