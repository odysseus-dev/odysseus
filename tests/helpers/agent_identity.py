"""The identity that the sign-in check gives to requests of the agent's own tools."""

import secrets


def accept_agent_tools(app):
    """Mark requests that carry the internal token, as the auth middleware in app.py does."""
    from core.middleware import INTERNAL_TOOL_HEADER, INTERNAL_TOOL_TOKEN, INTERNAL_TOOL_USER

    @app.middleware("http")
    async def mark(request, call_next):
        if secrets.compare_digest(request.headers.get(INTERNAL_TOOL_HEADER, ""), INTERNAL_TOOL_TOKEN):
            request.state.current_user = INTERNAL_TOOL_USER
        return await call_next(request)

    return app
