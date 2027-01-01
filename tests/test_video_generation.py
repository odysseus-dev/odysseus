import asyncio
import json
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]


def _read(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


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


def test_chat_upload_turns_animation_prompts_into_video_generation():
    routes = _read("routes/chat_routes.py")
    assert "do_generate_video" in routes
    assert "_video_intent" in routes
    assert "generate_video" in routes


def test_video_provider_call_uses_the_xai_videos_api():
    ai = _read("src/ai_interaction.py")
    assert "async def do_generate_video(" in ai
    assert "/videos/generations" in ai
    assert "/videos/{request_id}" in ai
    assert "respect_moderation" in ai
    assert ".mp4" in ai


def test_poll_errors_and_moderation_are_reported_instead_of_spinning():
    ai = _read("src/ai_interaction.py")
    assert "if poll.status_code == 202:" in ai
    assert "Video generation failed ({poll.status_code}): {detail}" in ai
    assert "rejected by the provider's " in ai
    assert '"content moderation. Try a different prompt or image."' in ai


def test_chat_renders_mp4_results_as_video_bubbles():
    renderer = _read("static/js/chatRenderer.js")
    assert "export function isVideoMediaSrc(" in renderer
    assert "data:video\\/" in renderer
    assert "document.createElement('video')" in renderer
    assert "media.controls = true" in renderer


def test_do_generate_video_rejects_empty_prompt_and_unsafe_download_url(monkeypatch):
    from src import ai_interaction

    empty = asyncio.run(ai_interaction.do_generate_video(""))
    assert "error" in empty

    monkeypatch.setattr(ai_interaction, "_resolve_model", lambda spec, owner=None: (
        "https://api.x.ai/v1/chat/completions", "grok-imagine-video-1.5", {"Authorization": "Bearer k"}
    ))
    monkeypatch.setattr(ai_interaction, "_require_allowed", lambda model, owner: None)

    async def fast_sleep(_sec):
        return None

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)

    def respond(request):
        if request.url.path.endswith("/videos/generations"):
            body = json.loads(request.content)
            assert body["model"] == "grok-imagine-video-1.5"
            return httpx.Response(202, json={"request_id": "req-1"})
        if request.url.path.endswith("/videos/req-1"):
            return httpx.Response(200, json={
                "status": "done",
                "video": {"url": "http://169.254.169.254/latest/meta-data", "respect_moderation": True},
            })
        raise AssertionError(f"unexpected request {request.url}")

    monkeypatch.setattr("src.url_safety.SafeAsyncTransport", lambda **_: httpx.MockTransport(respond))

    result = asyncio.run(ai_interaction.do_generate_video(
        "waves crashing", model_spec="grok-imagine-video-1.5", owner="alice", incognito=True,
    ))
    assert "unsafe video URL" in result.get("error", "")


def test_do_generate_video_enforces_account_policy_on_fallback_and_named_model(monkeypatch, tmp_path):
    from core.auth import AuthManager
    from src import ai_interaction

    accounts = AuthManager(str(tmp_path / "auth.json"))
    accounts.setup("admin", "admin-password-1234")
    accounts.create_user("alice", "alice-password-1234", is_admin=False)
    accounts.set_privileges("alice", {"allowed_models": ["gpt-4o"], "allowed_models_restricted": True})

    monkeypatch.setattr("core.auth.get_auth_manager", lambda *a, **k: accounts)
    monkeypatch.setattr("src.model_policy.auth_disabled", lambda: False)
    monkeypatch.setattr("src.settings.load_settings", lambda: {})
    monkeypatch.setattr(ai_interaction, "_configured_video_model", lambda owner=None: "grok-imagine-video")
    monkeypatch.setattr(ai_interaction, "_resolve_model", lambda spec, owner=None: (
        "https://api.x.ai/v1/chat/completions", spec, {"Authorization": "Bearer k"}
    ))

    requests = []

    def respond(request):
        requests.append(request)
        if request.url.path.endswith("/videos/generations"):
            return httpx.Response(202, json={"request_id": "req-ok"})
        if request.url.path.endswith("/videos/req-ok"):
            return httpx.Response(200, json={
                "status": "done",
                "video": {"url": "https://cdn.x.ai/out.mp4", "respect_moderation": True},
            })
        if str(request.url) == "https://cdn.x.ai/out.mp4":
            return httpx.Response(200, content=b"\x00\x00\x00\x18ftypmp42")
        raise AssertionError(f"unexpected request {request.url}")

    async def fast_sleep(_sec):
        return None

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)
    monkeypatch.setattr("src.url_safety.SafeAsyncTransport", lambda **_: httpx.MockTransport(respond))
    monkeypatch.setattr("src.url_safety.check_outbound_url", lambda *a, **k: (True, ""))

    # Automatic fallback (no model_spec, no admin video default) must check account policy.
    auto_denied = asyncio.run(ai_interaction.do_generate_video("waves", owner="alice", incognito=True))
    assert "not allowed" in auto_denied.get("error", "").lower()
    assert requests == []

    # Named model must also be refused with zero outbound requests.
    named_denied = asyncio.run(ai_interaction.do_generate_video(
        "waves", model_spec="grok-imagine-video", owner="alice", incognito=True,
    ))
    assert "not allowed" in named_denied.get("error", "").lower()
    assert requests == []

    # Allowing the video model permits automatic fallback to run.
    accounts.set_privileges("alice", {"allowed_models": ["gpt-4o", "grok-imagine-video"], "allowed_models_restricted": True})
    allowed = asyncio.run(ai_interaction.do_generate_video("waves", owner="alice", incognito=True))
    assert "error" not in allowed
    assert allowed["video_url"].startswith("data:video/mp4;base64,")
    assert any(r.url.path.endswith("/videos/generations") for r in requests)
