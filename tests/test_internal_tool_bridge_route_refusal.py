"""Route-level refusal of agent tool loopback on operator-only admin routes.

``core.middleware.require_admin`` accepts the internal-tool token so agent
tools can reach admin-gated routes without a cookie. The vault, data
export/import and API token routes are operator surfaces, so they reject that
token themselves through
``src.agent_runtime.authority.refuse_internal_tool_request``. These tests pin
the 403 at the route, independent of any tool-side path filtering, and check
that requests without the internal token still reach the route's own checks.
"""

import asyncio

import httpx
import pytest
from fastapi import FastAPI

from core.middleware import INTERNAL_TOOL_HEADER, INTERNAL_TOOL_TOKEN
from src.agent_runtime import authority


# Each router is mounted standalone so the test exercises exactly the guard,
# not the full app wiring.
def _build_app():
    app = FastAPI()
    import routes.vault.vault_routes as vault_routes
    import routes.backup_routes as backup_routes
    import routes.api_token_routes as api_token_routes

    app.include_router(vault_routes.setup_vault_routes())
    app.include_router(
        backup_routes.setup_backup_routes(
            memory_manager=None, preset_manager=None, skills_manager=None
        )
    )
    app.include_router(api_token_routes.setup_api_token_routes())
    return app


_REFUSED = [
    ("GET", "/api/vault/config"),
    ("POST", "/api/vault/unlock"),
    ("POST", "/api/vault/lock"),
    ("GET", "/api/export"),
    ("POST", "/api/import"),
    ("GET", "/api/tokens"),
    ("POST", "/api/tokens"),
    ("DELETE", "/api/tokens/abc123"),
]


@pytest.mark.parametrize("method, path", _REFUSED)
def test_internal_tool_bridge_is_refused(method, path):
    """The guard rejects an internal-tool request with 403 before the handler
    (and before require_admin would otherwise admit the internal token)."""
    app = _build_app()

    async def _call():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test",
                                     headers={INTERNAL_TOOL_HEADER: INTERNAL_TOOL_TOKEN}) as client:
            return await client.request(method, path, json={})

    resp = asyncio.run(_call())
    assert resp.status_code == 403, (method, path, resp.text)
    assert "agent tool bridge" in resp.text


@pytest.mark.parametrize("method, path", _REFUSED)
def test_non_internal_request_passes_the_guard(method, path):
    """A request without the internal-tool marker is NOT stopped by this
    guard; it proceeds to the route's own admin check (401/403 for missing
    admin cookie, or 4xx/2xx/422 for validation). The point is only that the
    bridge guard itself did not fire with its 403 message."""
    app = _build_app()

    async def _call():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.request(method, path, json={})

    resp = asyncio.run(_call())
    assert "agent tool bridge" not in resp.text


def test_refuse_internal_tool_request_unit():
    """Direct unit check on the shared guard: raises 403 for internal, passes
    (returns None) otherwise."""
    from fastapi import HTTPException
    from starlette.requests import Request

    def _req(internal):
        scope = {
            "type": "http",
            "headers": [(INTERNAL_TOOL_HEADER.lower().encode(),
                         INTERNAL_TOOL_TOKEN.encode())] if internal else [],
            "state": {},
        }
        return Request(scope)

    assert authority.refuse_internal_tool_request(_req(False)) is None
    with pytest.raises(HTTPException) as exc:
        authority.refuse_internal_tool_request(_req(True))
    assert exc.value.status_code == 403
