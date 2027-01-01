"""Private HTTP MCP endpoint and administrator-initiated Odysseus registration."""

import asyncio
from contextlib import asynccontextmanager, contextmanager
import hmac
import os
import re
import secrets
import socket
import stat
from urllib.parse import urlsplit

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import Response
import uvicorn

import workers


def _address():
    host = os.getenv("AW_MCP_HOST", "127.0.0.1").lower()
    port = int(os.getenv("AW_MCP_PORT", "8787"))
    if host not in {"127.0.0.1", "localhost", "agent-workers"} or not 1024 <= port <= 65535:
        raise ValueError("Use the private agent-workers service or localhost and an unprivileged MCP port.")
    return host, port


def _key():
    state = workers.STATE
    state.mkdir(exist_ok=True, mode=0o700)
    info = state.lstat()
    if not stat.S_ISDIR(info.st_mode) or (os.name == "posix" and
            (info.st_uid != os.geteuid() or info.st_mode & 0o022)):
        raise ValueError("Expected a private worker state directory.")
    path = state / "portable-mcp.key"
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        pass
    else:
        with os.fdopen(fd, "wb") as stream:
            stream.write(secrets.token_bytes(32))
            stream.flush()
            os.fsync(fd)
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != 32 or
            (os.name == "posix" and (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600))):
        raise ValueError("Expected a private MCP key file with mode 0600.")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as stream:
        key = stream.read(33)
        if not os.path.samestat(info, os.fstat(fd)) or len(key) != 32:
            raise ValueError("MCP key changed while opening it.")
        return key


def _endpoint():
    host, port = _address()
    authority = f"{host}:{port}"
    # Stock Odysseus accepts a URL, not arbitrary MCP headers. Only the scoped
    # capability goes into its admin-only integration record. Never log the URL.
    token = hmac.digest(_key(), f"workers-mcp-v1:{authority}".encode(), "sha256")
    return f"http://{authority}/mcp/{token.hex()}"


async def agent_status(portal, auth):
    url = _endpoint()
    async with portal.client.get(portal.upstream + "/api/mcp/servers", headers=auth,
                                 allow_redirects=False, auto_decompress=True, timeout=10) as response:
        if response.status != 200:
            return "unknown", None
        for server in await response.json():
            if server.get("transport") == "http" and server.get("url") == url:
                status = server["status"] if server.get("is_enabled", True) else "disabled"
                return status, server["id"]
    return "unconfigured", None


async def connect(portal, auth):
    async with portal.connect_lock:
        status, key = await agent_status(portal, auth)
        if status in ("connected", "connecting"):
            return {"agent": status}
        path = portal.upstream + "/api/mcp/servers"
        if status == "disabled":
            raise ValueError("Enable Agent Workers in Odysseus Integrations before reconnecting.")
        if key and re.fullmatch(r"[a-zA-Z0-9_-]+", str(key)):
            path += f"/{key}/reconnect"
            data = {}
        elif status == "unconfigured":
            data = {"name": "Agent Workers", "transport": "http", "url": _endpoint()}
        else:
            raise ValueError("Check Odysseus MCP server settings.")
        async with portal.client.post(path, data=data, headers=auth, allow_redirects=False,
                                      auto_decompress=True, timeout=35) as response:
            if not 200 <= response.status < 300:
                raise ValueError(f"Odysseus refused the connection ({response.status}). Check Integrations.")
        return {"agent": (await agent_status(portal, auth))[0]}


async def _application():
    host, port = _address()
    security = TransportSecuritySettings(allowed_hosts=[f"{host}:{port}"], allowed_origins=[])
    server = FastMCP("Agent workers", stateless_http=True, json_response=True, transport_security=security)
    # Share only the functions already registered as tools on the stdio server.
    for tool in await workers.server.list_tools():
        server.add_tool(getattr(workers, tool.name), annotations=tool.annotations,
                        structured_output=tool.outputSchema is not None)
    app = server.streamable_http_app()
    path = urlsplit(_endpoint()).path.encode("ascii")

    async def guarded(scope, receive, send):
        if scope["type"] == "http":
            if scope["query_string"] or not hmac.compare_digest(scope["raw_path"], path):
                return await Response(status_code=404)(scope, receive, send)
            scope = dict(scope, path="/mcp", raw_path=b"/mcp")
        await app(scope, receive, send)

    return guarded


class _EmbeddedServer(uvicorn.Server):
    @contextmanager
    def capture_signals(self):
        # The aiohttp manager owns process-level signals and shutdown.
        yield


@asynccontextmanager
async def serve():
    """Keep a separate, MCP-only listener alive for the manager's lifetime."""
    bind = os.getenv("AW_MCP_BIND", "127.0.0.1")
    if bind not in {"127.0.0.1", "0.0.0.0"}:
        raise ValueError("Invalid AW_MCP_BIND. Bind to loopback or the isolated sidecar network.")
    _, port = _address()
    config = uvicorn.Config(await _application(), host=bind, port=port, ws="none",
                            access_log=False, log_config=None, proxy_headers=False,
                            lifespan="on", timeout_graceful_shutdown=5)
    server = _EmbeddedServer(config)
    # Prebind so an occupied port raises an ordinary error instead of exiting the manager.
    with socket.create_server((bind, port)) as listener:
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    if task.done():
                        await task
                        raise RuntimeError("Private MCP listener could not start.")
                    await asyncio.sleep(.01)
            yield
        finally:
            server.should_exit = True
            await task
