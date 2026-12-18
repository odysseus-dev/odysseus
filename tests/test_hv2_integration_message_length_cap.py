"""dev's chat_stream message length cap holds on every Harness V2 route path.

dev rejects an oversized message before any intent work. The integration
placed the Harness native HTTP dispatch (and the D13 cohort claim) ahead of
that cap, so with native HTTP enabled an oversized agent message reached the
native runtime unbounded. The cap now runs before either dispatch.
"""
from types import SimpleNamespace
from unittest import mock

import pytest
from fastapi import HTTPException

import routes.chat_routes as chat_routes

OVERSIZED = "agent unsubscribe " * 4000  # 72,000 characters, over the 50,000 limit


def _chat_stream():
    router = chat_routes.setup_chat_routes(
        session_manager=mock.MagicMock(),
        chat_handler=mock.MagicMock(),
        chat_processor=mock.MagicMock(),
        memory_manager=mock.MagicMock(),
        research_handler=mock.MagicMock(),
        upload_handler=mock.MagicMock(),
        webhook_manager=mock.MagicMock(),
    )
    return next(
        route.endpoint for route in router.routes
        if route.path == "/api/chat_stream" and "POST" in getattr(route, "methods", set())
    )


class _NativeRequest:
    """An agent-mode form request to an app with native HTTP enabled."""

    headers = {"content-type": "multipart/form-data"}

    def __init__(self, message):
        self.state = SimpleNamespace(api_token_scopes=None)
        self.app = SimpleNamespace(state=SimpleNamespace(_hv2_effective_config={"native_http": True}))
        self._form = {"message": message, "session": "s1", "mode": "agent"}

    async def form(self):
        return self._form


@pytest.mark.asyncio
async def test_oversized_message_is_refused_before_the_native_http_dispatch():
    endpoint = _chat_stream()
    with mock.patch.object(chat_routes, "_native_http_response") as native:
        with pytest.raises(HTTPException) as refused:
            await endpoint(_NativeRequest(OVERSIZED))
    assert refused.value.status_code == 400
    assert "maximum length" in str(refused.value.detail).lower()
    native.assert_not_called()


@pytest.mark.asyncio
async def test_oversized_message_is_refused_before_a_d13_cohort_claim():
    endpoint = _chat_stream()
    with mock.patch("src.agent_runtime.live_d13.claim_live_d13") as claim:
        with pytest.raises(HTTPException) as refused:
            await endpoint(_NativeRequest(OVERSIZED))
    assert refused.value.status_code == 400
    claim.assert_not_called()


@pytest.mark.asyncio
async def test_a_message_within_the_limit_still_reaches_the_native_http_dispatch():
    endpoint = _chat_stream()
    sentinel = object()
    with mock.patch.object(chat_routes, "_native_http_response", return_value=sentinel) as native:
        assert await endpoint(_NativeRequest("Summarize my notes.")) is sentinel
    native.assert_called_once()
