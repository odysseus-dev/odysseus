"""Apply MCP enable and disable requests from Settings and the agent in order."""

import asyncio
import json
import logging
from weakref import WeakValueDictionary

from core.database import McpServer

logger = logging.getLogger(__name__)
_toggle_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


def mcp_toggle_lock(server_id: str) -> asyncio.Lock:
    """Serialize a server's background startup and subsequent toggles."""
    return _toggle_locks.setdefault(server_id, asyncio.Lock())


async def set_mcp_enabled(manager, session_factory, server_id: str, enabled: bool):
    """Return the saved name and live status, or None for an unknown server."""
    # Keep the lock through startup and teardown, but never keep a DB session
    # open while waiting on a transport. Other servers can change independently.
    async with mcp_toggle_lock(server_id):
        db = session_factory()
        try:
            server = db.query(McpServer).filter(McpServer.id == server_id).first()
            if not server:
                return None
            name = server.name
            if enabled:
                try:
                    args = json.loads(server.args) if server.args else []
                    env = json.loads(server.env) if server.env else {}
                    if not isinstance(args, list) or not isinstance(env, dict):
                        raise ValueError
                except (TypeError, ValueError):
                    return name, "invalid"
                connection = dict(
                    server_id=server.id, name=name, transport=server.transport,
                    command=server.command, args=args, env=env, url=server.url,
                )
            server.is_enabled = enabled
            db.commit()
        finally:
            db.close()

        if manager is None:
            return name, "unavailable"
        turn = asyncio.current_task()
        cancellations = turn.cancelling()
        try:
            if not enabled:
                await manager.disconnect_server(server_id)
                # Stdio cleanup may swallow cancellation while awaiting the owner.
                if turn.cancelling() > cancellations:
                    raise asyncio.CancelledError
                return name, "disconnected"

            status = manager.get_server_status(server_id).get("status")
            if status not in ("connected", "connecting", "needs_auth"):
                # Match the manager's startup timeout so a queued disable can proceed.
                async with asyncio.timeout(20):
                    if connection["transport"] == "sse":
                        # A later disable must not close an AnyIO scope on the
                        # chat turn or Settings request that enabled the server.
                        connected = await manager.start_owned_connection(
                            server_id, lambda: manager.connect_server(**connection)
                        )
                    else:
                        connected = await manager.connect_server(**connection)
                    if connected:
                        return name, "connected"
                status = manager.get_server_status(server_id).get("status")
            return name, status
        except asyncio.CancelledError:
            # The transport can be cancelled independently of the caller.
            if turn.cancelling() > cancellations:
                raise
            return name, "interrupted"
        except Exception as exc:
            logger.warning("MCP live update failed for %s (%s)", server_id, type(exc).__name__)
            return name, "failed"
