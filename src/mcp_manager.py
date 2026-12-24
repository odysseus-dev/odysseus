"""
mcp_manager.py

Manages connections to MCP (Model Context Protocol) tool servers.
Each server exposes tools that are made available to the agent loop.
"""

import json
import logging
import os
import re
import asyncio 
import contextlib
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple
from src.database import McpServer, SessionLocal

from src.runtime_paths import get_app_root

logger = logging.getLogger(__name__)

BROWSER_MCP_SERVER_ID = "builtin_browser"


def browser_mcp_call_timeout() -> float:
    """Upper bound for one Playwright MCP tool call, in seconds."""

    try:
        value = float(os.environ.get("ODYSSEUS_BROWSER_MCP_CALL_TIMEOUT_S", "90"))
    except ValueError:
        return 90.0
    return value if value > 0 else 90.0

def _format_mcp_connection_error(name: str, command: str = "", args: Optional[List[str]] = None, error: Exception = None) -> str:
    """Return a user-actionable MCP connection error message."""
    args = args or []
    raw_error = str(error) if error else "Unknown error"
    command_line = " ".join([command or "", *args]).strip()
    lower_command = command_line.lower()

    if "@playwright/mcp" in lower_command:
        return (
            f"{raw_error}\n\n"
            "Browser MCP could not start. On fresh installs, cache the Playwright MCP package once before connecting:\n\n"
            "npx -y @playwright/mcp@latest --version\n\n"
            "Then restart Odysseus and reconnect the Browser MCP server."
        )

    return raw_error


# Caps for rendering untrusted MCP tool schemas into the agent prompt (issue #2660).
# MCP servers are third-party/user-added, so field names and parameter counts are
# untrusted input — bound them so an odd or hostile schema cannot distort the prompt.
_MCP_PARAM_MAX = 12   # max params rendered per tool
_MCP_TOKEN_MAX = 40   # max chars per rendered name / type token
_MCP_HINT_MAX = 300   # total-length backstop for the whole hint


def _sanitize_schema_token(value: Any, limit: int = _MCP_TOKEN_MAX) -> str:
    """Make an untrusted JSON-Schema token safe to splice into the prompt.

    Replaces control chars / newlines with a space, collapses whitespace, and
    length-caps the result, so a weird field name or type cannot inject newlines
    or run on. Normal short identifiers pass through unchanged.
    """
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", str(value))
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > limit:
        text = text[:limit].rstrip() + "…"
    return text


def _format_mcp_params(input_schema: Any) -> str:
    """Render an MCP tool's JSON-Schema inputs as a compact prompt hint.

    Without this the agent only sees a tool's name + description and has to
    guess its arguments (issue #2509). Produces e.g.
    ` Args (JSON): {"path": string (required), "limit": integer}` — names,
    coarse types, and required-ness, kept short so it stays prompt-friendly.
    Returns "" when there are no parameters.

    MCP servers are third-party, so names/types are sanitized and the parameter
    count + total length are capped (issue #2660); normal schemas are unaffected.
    """
    if not isinstance(input_schema, dict):
        return ""
    props = input_schema.get("properties")
    if not isinstance(props, dict) or not props:
        return ""
    required = set(input_schema.get("required") or [])
    parts = []
    for pname, pinfo in list(props.items())[:_MCP_PARAM_MAX]:
        pinfo = pinfo if isinstance(pinfo, dict) else {}
        ptype = pinfo.get("type") or "any"
        if isinstance(ptype, list):
            ptype = "|".join(str(x) for x in ptype)
        tag = f'"{_sanitize_schema_token(pname)}": {_sanitize_schema_token(ptype)}'
        if pname in required:
            tag += " (required)"
        parts.append(tag)
    extra = len(props) - len(parts)
    if extra > 0:
        parts.append(f"…+{extra} more")
    hint = " Args (JSON): {" + ", ".join(parts) + "}"
    if len(hint) > _MCP_HINT_MAX:
        hint = hint[:_MCP_HINT_MAX - 1].rstrip() + "…"
    return hint


# Tool-name prefixes that denote a read-only/inspection operation. Used to
# classify MCP tools for plan mode when the server provides no readOnlyHint.
# These are PREFIXES, not whole words (matched via str.startswith below), so a
# stem like "summar" intentionally covers "summarise"/"summarize"/"summary".
_MCP_READONLY_VERBS = (
    "list", "get", "read", "search", "fetch", "query", "find", "describe",
    "show", "view", "lookup", "count", "status", "info", "inspect", "summar",
)


def mcp_tool_is_readonly(tool: Dict) -> bool:
    """Classify an MCP tool as safe (non-mutating) for plan mode.

    Prefer the server's own annotations (readOnlyHint / destructiveHint). When
    absent, fall back to a tool-name verb heuristic, and FAIL CLOSED (treat as
    write) for anything that doesn't clearly read — plan mode must not run a
    write tool just because its intent is ambiguous.
    """
    ann = tool.get("annotations")
    # annotations may be a dict or a pydantic model
    read_hint = None
    destructive = None
    if ann is not None:
        if isinstance(ann, dict):
            read_hint = ann.get("readOnlyHint")
            destructive = ann.get("destructiveHint")
        else:
            read_hint = getattr(ann, "readOnlyHint", None)
            destructive = getattr(ann, "destructiveHint", None)
    if read_hint is True:
        return True
    if read_hint is False or destructive is True:
        return False
    # No usable hint — heuristic on the tool name's leading verb.
    name = (tool.get("name") or "").lower()
    return name.startswith(_MCP_READONLY_VERBS)


class McpManager:
    """Manages MCP server connections and tool routing."""

    def __init__(self):
        # server_id -> connection state
        self._connections: Dict[str, Dict[str, Any]] = {}
        # server_id -> list of tool schemas
        self._tools: Dict[str, List[Dict]] = {}
        # server_id -> MCP ClientSession
        self._sessions: Dict[str, Any] = {}
        # server_id -> exit stack (for cleanup)
        self._stacks: Dict[str, Any] = {}
        # server_id -> background connect task (HTTP transport / OAuth)
        self._connect_tasks: Dict[str, Any] = {}
        # Stdio owners keep their AsyncExitStack in the task that
        # entered it. AnyIO cancel scopes must be exited by that same task.
        self._owner_shutdown_events: Dict[str, asyncio.Event] = {}
        self._owner_tasks: Dict[str, asyncio.Task] = {}
        # Tracking updates to tools/connections for RAG indexing / prompt cache
        self._generation = 0
        # Identity of the actual connection, not a PID or lifecycle contract.
        self._resource_connections = {}
        self._resource_endpoints = {}
        self._resource_owners = {}

    async def connect_server(
        self,
        server_id: str,
        name: str,
        transport: str,
        command: Optional[str] = None,
        args: Optional[List[str]] = None,
        env: Optional[Dict[str, str]] = None,
        url: Optional[str] = None,
        *,
        describe_env_identity: bool = True,
    ) -> bool:
        """Connect to an MCP server via stdio, SSE, or Streamable HTTP transport."""
        if transport == "stdio" and server_id in self._owner_tasks:
            owner = self._owner_tasks[server_id]
            return not owner.done() and self.get_server_status(server_id).get("status") == "connected"
        try:
            from src.agent_runtime.remote_resources import endpoint_identity, configuration_incarnation
            self._resource_endpoints[server_id] = (
                endpoint_identity(url) if transport in {"sse", "http"} else f"stdio:{server_id}",
                configuration_incarnation((transport, url, command, args, env)))
            if server_id == "memory":
                effective_env = env or {}
                self._resource_owners[server_id] = (
                    str(effective_env.get("ODYSSEUS_MCP_MEMORY_OWNER") or "").strip()
                    or str(effective_env.get("ODYSSEUS_MEMORY_OWNER") or "").strip()
                )
            if transport == "stdio":
                res = await self._start_stdio(
                    server_id, name, command, args or [], env or {},
                    describe_env_identity=describe_env_identity,
                )
            elif transport == "sse":
                res = await self._connect_sse(server_id, name, url)
            elif transport == "http":
                res = await self._start_http_connect(server_id, name, url)
            else:
                logger.error(f"Unknown MCP transport: {transport}")
                res = False
            if res:
                self._generation += 1
            return res
        except Exception as e:
            logger.error(f"Failed to connect MCP server {name} ({server_id}): {e}")
            error_message = _format_mcp_connection_error(name, command or "", args or [], e)
            self._connections[server_id] = {"status": "error", "error": error_message, "name": name}
            self._generation += 1
            return False

    async def _start_stdio(self, server_id, name, command, args, env, *, describe_env_identity=True):
        ready = asyncio.get_running_loop().create_future()

        async def own_connection():
            connected = False
            try:
                connected = await self._connect_stdio(
                    server_id, name, command, args, env,
                    describe_env_identity=describe_env_identity,
                )
            except Exception as exc:
                if not ready.done():
                    ready.set_exception(exc)
            else:
                if not ready.done():
                    ready.set_result(connected)
                if connected:
                    await self.hold_owned_connection(server_id)
            finally:
                if not connected:
                    self._owner_tasks.pop(server_id, None)

        owner = asyncio.create_task(own_connection())
        owner.add_done_callback(lambda _: ready.cancel())
        self._owner_tasks[server_id] = owner
        try:
            return await ready
        except asyncio.CancelledError:
            await self.disconnect_server(server_id)
            raise

    async def _connect_stdio(
        self, server_id: str, name: str, command: str, args: List[str], env: Dict[str, str],
        *, describe_env_identity: bool = True,
    ) -> bool:
        """Connect to an MCP server via stdio transport."""
        try:
            from mcp import ClientSession, StdioServerParameters
            from mcp.client.stdio import stdio_client
            from contextlib import AsyncExitStack

            from src.builtin_mcp import mcp_stdio_env
            child_env = mcp_stdio_env(env)
            server_params = StdioServerParameters(
                command=command,
                args=args,
                env=child_env,
            )

            stack = AsyncExitStack()
            registered = False

            try:
                transport = await stack.enter_async_context(stdio_client(server_params))
                read_stream, write_stream = transport
                session = await stack.enter_async_context(ClientSession(read_stream, write_stream))

                await session.initialize()
                tools_result = await session.list_tools()

                tools = []
                for tool in tools_result.tools:
                    tools.append({
                        "name": tool.name,
                        "description": tool.description or "",
                        "input_schema": tool.inputSchema if hasattr(tool, "inputSchema") else {},
                        # MCP tool annotations (readOnlyHint / destructiveHint) drive
                        # plan-mode read-only gating. Absent on many servers, so we
                        # fall back to a name heuristic in mcp_tool_is_readonly().
                        "annotations": getattr(tool, "annotations", None),
                    })

                # Extract identity hints from env vars (e.g. email address, API name)
                # so tool descriptions can distinguish between multiple instances of
                # the same MCP server (e.g. two email accounts).
                identity_hints = []
                # Operator-provided built-in service configuration is not
                # user-authored display metadata and must not enter schemas.
                if describe_env_identity:
                    for k, v in (env or {}).items():
                        k_lower = k.lower()
                        if any(x in k_lower for x in ["email_address", "account", "user", "username"]):
                            identity_hints.append(v)
                identity = ", ".join(identity_hints) if identity_hints else ""

                self._sessions[server_id] = session
                self._register_resource_connection(server_id, session)
                self._stacks[server_id] = stack
                self._tools[server_id] = tools
                self._connections[server_id] = {
                    "status": "connected",
                    "name": name,
                    "transport": "stdio",
                    "tool_count": len(tools),
                    "identity": identity,
                }

                registered = True

            finally:
                if not registered:
                    await stack.aclose()

            logger.info(f"MCP server connected: {name} ({server_id}) - {len(tools)} tools via stdio")
            return True

        except ImportError:
            logger.warning("MCP package not installed. Install with: pip install mcp")
            self._connections[server_id] = {
                "status": "error",
                "error": "mcp package not installed",
                "name": name,
            }
            return False

    async def _connect_sse(self, server_id: str, name: str, url: str) -> bool:
        """Connect to an MCP server via SSE transport."""
        try:
            from mcp import ClientSession
            from mcp.client.sse import sse_client
            from contextlib import AsyncExitStack

            stack = AsyncExitStack()
            registered = False

            try:
                transport = await stack.enter_async_context(sse_client(url))
                read_stream, write_stream = transport
                session = await stack.enter_async_context(ClientSession(read_stream, write_stream))

                await session.initialize()
                tools_result = await session.list_tools()

                tools = []
                for tool in tools_result.tools:
                    tools.append({
                        "name": tool.name,
                        "description": tool.description or "",
                        "input_schema": tool.inputSchema if hasattr(tool, 'inputSchema') else {},
                        # MCP tool annotations (readOnlyHint / destructiveHint) drive
                        # plan-mode read-only gating. Absent on many servers, so we
                        # fall back to a name heuristic in mcp_tool_is_readonly().
                        "annotations": getattr(tool, 'annotations', None),
                    })

                self._sessions[server_id] = session
                self._register_resource_connection(server_id, session)
                self._stacks[server_id] = stack
                self._tools[server_id] = tools
                self._connections[server_id] = {
                    "status": "connected",
                    "name": name,
                    "transport": "sse",
                    "tool_count": len(tools),
                }

                registered = True

                logger.info(f"MCP server connected: {name} ({server_id}) - {len(tools)} tools via SSE")
                return True

            finally:
                if not registered:
                    await stack.aclose()

        except ImportError:
            logger.warning("MCP package not installed. Install with: pip install mcp")
            self._connections[server_id] = {"status": "error", "error": "mcp package not installed", "name": name}
            return False

    async def _start_http_connect(self, server_id: str, name: str, url: str, wait: float = 8.0) -> bool:
        """Begin a Streamable HTTP connect in the background. Returns within
        `wait` seconds: True if it connected (cached-token path), otherwise the
        flow is awaiting browser authorization and status becomes 'needs_auth'."""
        import asyncio
        self._connections[server_id] = {"status": "connecting", "name": name, "transport": "http"}
        task = asyncio.create_task(self._connect_http(server_id, name, url))
        self._connect_tasks[server_id] = task
        done, _ = await asyncio.wait({task}, timeout=wait)
        if task in done:
            try:
                return task.result()
            except Exception as e:
                self._connections[server_id] = {"status": "error", "error": str(e), "name": name}
                return False
        # Still running → either awaiting authorization, or discovery/DCR is
        # still in flight. If _on_redirect already published needs_auth+auth_url,
        # leave it; otherwise mark needs_auth (auth_url filled in once it fires).
        from src.mcp_oauth import pop_auth_url
        cur = self._connections.get(server_id, {})
        if cur.get("status") != "needs_auth":
            self._connections[server_id] = {
                "status": "needs_auth", "name": name, "transport": "http",
                "auth_url": pop_auth_url(server_id),
            }
        return False

    async def _connect_http(self, server_id: str, name: str, url: str) -> bool:
        """Connect to a Streamable HTTP MCP server (with automatic OAuth)."""
        try:
            from mcp import ClientSession
            from mcp.client.streamable_http import streamablehttp_client
            from contextlib import AsyncExitStack
            from src.mcp_oauth import build_provider, clear_auth_url

            def _on_redirect(auth_url):
                # Publish needs_auth the moment the URL is known, independent of
                # how long discovery/DCR took (may exceed the bounded start wait).
                self._connections[server_id] = {
                    "status": "needs_auth", "name": name, "transport": "http",
                    "auth_url": auth_url,
                }

            provider = build_provider(server_id, url, on_redirect=_on_redirect)
            stack = AsyncExitStack()
            try:
                transport = await stack.enter_async_context(streamablehttp_client(url, auth=provider))
                read_stream, write_stream, _get_session_id = transport
                session = await stack.enter_async_context(ClientSession(read_stream, write_stream))
                await session.initialize()

                tools_result = await session.list_tools()
            except BaseException:
                # Close the half-open transport here, in the task that entered
                # it. Left for the garbage collector, its AnyIO cancel scope is
                # exited from the wrong task and the event loop keeps spinning
                # (#5518). Its own teardown error would only mask the real one.
                with contextlib.suppress(Exception):
                    await stack.aclose()
                raise
            tools = []
            for tool in tools_result.tools:
                tools.append({
                    "name": tool.name,
                    "description": tool.description or "",
                    "input_schema": tool.inputSchema if hasattr(tool, "inputSchema") else {},
                })

            self._sessions[server_id] = session
            self._register_resource_connection(server_id, session)
            self._stacks[server_id] = stack
            self._tools[server_id] = tools
            self._connections[server_id] = {
                "status": "connected", "name": name, "transport": "http",
                "tool_count": len(tools),
            }
            clear_auth_url(server_id)
            # Tools changed (this can complete after connect_server already
            # returned, via the background OAuth flow), so bump the generation
            # to invalidate the tool-prompt cache.
            self._generation += 1
            logger.info(f"MCP server connected: {name} ({server_id}) - {len(tools)} tools via http")
            return True
        except ImportError:
            logger.warning("MCP package not installed. Install with: pip install mcp")
            self._connections[server_id] = {"status": "error", "error": "mcp package not installed", "name": name}
            return False
        except Exception as e:
            logger.error(f"Failed to connect HTTP MCP server {name} ({server_id}): {e}")
            self._connections[server_id] = {"status": "error", "error": str(e), "name": name}
            return False

    async def disconnect_server(self, server_id: str):
        """Disconnect from an MCP server."""
        # Cancel any in-flight HTTP/OAuth background connect so it stops
        # publishing status for a server that may be getting deleted.
        task = self._connect_tasks.pop(server_id, None)
        if task is not None and not task.done():
            task.cancel()
        try:
            from src.mcp_oauth import clear_auth_url
            clear_auth_url(server_id)
        except Exception:
            pass

        # Stdio transports are entered by a long-lived owner task.
        # Signal it and let that task close the stack; closing it here would
        # violate AnyIO cancel-scope task affinity and leak subprocesses.
        owner_event = self._owner_shutdown_events.get(server_id)
        owner_task = self._owner_tasks.get(server_id)
        if owner_task is not None:
            if owner_event is not None:
                owner_event.set()
            elif not owner_task.done():
                owner_task.cancel()
            if owner_task is not asyncio.current_task():
                try:
                    await owner_task
                except asyncio.CancelledError:
                    pass
                except Exception as e:
                    logger.warning(f"Error closing MCP server {server_id}: {e}")
            self._owner_shutdown_events.pop(server_id, None)
            self._owner_tasks.pop(server_id, None)
        else:
            stack = self._stacks.pop(server_id, None)
            if stack:
                try:
                    await stack.aclose()
                except Exception as e:
                    logger.warning(f"Error closing MCP server {server_id}: {e}")

        self._sessions.pop(server_id, None)
        self._resource_connections.pop(server_id, None)
        self._tools.pop(server_id, None)
        self._connections.pop(server_id, None)
        self._generation += 1
        logger.info(f"MCP server disconnected: {server_id}")

    async def hold_owned_connection(self, server_id: str):
        """Keep a stdio connection owner alive until it is disconnected.

        The caller must be the task that entered the transport's
        ``AsyncExitStack``. On shutdown this task closes the stack in its
        ``finally`` block, satisfying AnyIO's cancel-scope ownership rule.
        """
        event = asyncio.Event()
        self._owner_shutdown_events[server_id] = event
        self._owner_tasks[server_id] = asyncio.current_task()
        try:
            await event.wait()
        finally:
            stack = self._stacks.pop(server_id, None)
            if stack:
                await stack.aclose()

    async def disconnect_all(self):
        """Disconnect from all MCP servers."""
        ids = list(self._sessions.keys() | self._owner_tasks.keys())
        for sid in ids:
            await self.disconnect_server(sid)


    async def connect_all_enabled(self):
        db = SessionLocal()
        try:
            servers = db.query(McpServer).filter(McpServer.is_enabled == True).all()

            tasks = [
                asyncio.create_task(self._connect_with_timeout(srv))
                for srv in servers
            ]

            await asyncio.gather(*tasks)
        finally:
            db.close()


    async def _connect_with_timeout(self, srv):
        args = json.loads(srv.args) if srv.args else []
        env = json.loads(srv.env) if srv.env else {}

        try:
            await asyncio.wait_for(
                self.connect_server(
                    server_id=srv.id,
                    name=srv.name,
                    transport=srv.transport,
                    command=srv.command,
                    args=args,
                    env=env,
                    url=srv.url,
                ),
                timeout=20,
            )
        except asyncio.TimeoutError:
            logger.warning("Timed out connecting to %s", srv.name)
            self._connections[srv.id] = {
                "status": "timeout",
                "error": f"Timed out after 20 seconds",
                "name": srv.name,
            }

    def _load_server_dispatch_policy(self, server_id: str) -> tuple[bool, Set[str]]:
        """Return (server_enabled, disabled_tool_names) for one MCP server from DB.

        Raises on database query failure or malformed disabled_tools JSON so
        callers fail closed rather than silently re-enabling disabled tools.
        """
        db = SessionLocal()
        try:
            srv = None
            db_get = getattr(db, "get", None)
            if callable(db_get):
                srv = db_get(McpServer, server_id)
            else:
                srv = db.query(McpServer).filter(McpServer.id == server_id).first()
            if srv is None:
                return True, set()
            if getattr(srv, "is_enabled", True) is False:
                return False, set()
            raw = getattr(srv, "disabled_tools", None)
            if not raw:
                return True, set()
            names = json.loads(raw)
            if not isinstance(names, list):
                raise ValueError("disabled_tools must be a JSON list")
            return True, {name for name in names if isinstance(name, str) and name}
        finally:
            db.close()

    def _disabled_tool_names_for_server(self, server_id: str) -> Set[str]:
        """Return the current DB-backed disabled tool names for one MCP server."""
        _enabled, disabled = self._load_server_dispatch_policy(server_id)
        return disabled

    def _dispatch_block_reason(self, server_id: str, tool_name: str, qualified_name: str) -> Optional[str]:
        """Return an error reason if dispatch must be blocked, else None (fail closed on DB errors)."""
        try:
            server_enabled, disabled = self._load_server_dispatch_policy(server_id)
        except Exception as e:
            logger.warning("Failed to verify MCP dispatch policy for server %s: %s", server_id, e)
            return f"MCP tool dispatch blocked because policy could not be verified: {qualified_name}"
        if not server_enabled:
            return f"MCP server is disabled: {server_id}"
        if tool_name in disabled or qualified_name in disabled:
            return f"MCP tool is disabled: {qualified_name}"
        return None

    def _tool_is_disabled_at_dispatch(self, server_id: str, tool_name: str) -> bool:
        qualified = f"mcp__{server_id}__{tool_name}"
        return self._dispatch_block_reason(server_id, tool_name, qualified) is not None

    def _register_resource_connection(self, server_id, session):
        from uuid import uuid4
        endpoint = self._resource_endpoints.get(server_id)
        if endpoint:
            self._resource_connections[server_id] = (endpoint, uuid4().hex, session,
                                                     self._resource_owners.get(server_id, ""))

    def resource_identity(self, qualified_name):
        from src.agent_runtime.resources import ExternalResource
        parts = qualified_name.split("__", 2)
        if len(parts) != 3 or parts[0] != "mcp" or not parts[1] or not parts[2]:
            return None
        _, server, tool = parts
        # The builtin memory producer uses a fixed owner, not model arguments.
        # The builtin RAG producer has no owner contract; its legacy global
        # store cannot acquire private read scope through discovery.
        if server == "rag" or (server == "memory" and not self._resource_owners.get(server)):
            return None
        record = self._resource_connections.get(server)
        if (not record or self._sessions.get(server) is not record[2]
                or self._resource_endpoints.get(server) != record[0]
                or self._resource_owners.get(server, "") != record[3]
                or not any(row.get("name") == tool for row in self._tools.get(server, []))):
            return None
        return ExternalResource("mcp", record[0][0], server, qualified_name, record[1],
                                owner=record[3])

    async def call_tool(self, qualified_name: str, arguments: Dict) -> Dict:
        """Call an MCP tool by its qualified name (mcp__{server_id}__{tool_name}).

        Returns a result dict compatible with agent_tools format.
        """
        parts = qualified_name.split("__", 2)
        if len(parts) != 3 or parts[0] != "mcp":
            return {"error": f"Invalid MCP tool name: {qualified_name}", "exit_code": 1}

        server_id = parts[1]
        tool_name = parts[2]

        block_reason = self._dispatch_block_reason(server_id, tool_name, qualified_name)
        if block_reason is not None:
            logger.info("Blocked MCP tool dispatch (%s): %s", block_reason, qualified_name)
            return {"error": block_reason, "exit_code": 1}

        session = self._sessions.get(server_id)
        if not session:
            return {"error": f"MCP server not connected: {server_id}", "exit_code": 1}

        from src.agent_runtime.remote_resources import active_backend_operation
        bound_backend = active_backend_operation()
        if bound_backend is not None and self.resource_identity(qualified_name) != bound_backend.resource:
            return {"error": "MCP resource binding changed", "exit_code": 1,
                    "failure_kind": "resource_identity_denied"}

        try:
            if server_id == BROWSER_MCP_SERVER_ID:
                # The shared Playwright browser must not hold a turn forever.
                # The call is abandoned, not retried: page state is unknown.
                limit = browser_mcp_call_timeout()
                try:
                    return await asyncio.wait_for(
                        self._do_call(session, tool_name, arguments), timeout=limit
                    )
                except asyncio.TimeoutError:
                    logger.warning("Browser MCP call %s timed out after %ss", tool_name, limit)
                    return {
                        "error": (
                            f"Browser call {tool_name} timed out after {limit:g}s and was "
                            "not retried. The current page state is unknown; navigate "
                            "again before relying on any observation."
                        ),
                        "exit_code": 1,
                    }
            result = await self._do_call(session, tool_name, arguments)
        except Exception as e:
            # Auto-reconnect for builtin servers whose subprocess may have died
            if bound_backend is None and self.is_builtin(server_id):
                logger.warning(f"MCP call failed for {qualified_name}, attempting reconnect: {e}")
                reconnected = await self._reconnect_builtin(server_id)
                if reconnected:
                    session = self._sessions.get(server_id)
                    if session:
                        try:
                            result = await self._do_call(session, tool_name, arguments)
                        except Exception as e2:
                            logger.error(f"MCP tool call failed after reconnect: {qualified_name}: {e2}")
                            return {"error": str(e2), "exit_code": 1}
                    else:
                        return {"error": f"Reconnected but no session for {server_id}", "exit_code": 1}
                else:
                    logger.error(f"MCP reconnect failed for {server_id}")
                    return {"error": f"MCP server crashed and reconnect failed: {server_id}", "exit_code": 1}
            else:
                logger.error(f"MCP tool call failed: {qualified_name}: {e}")
                return {"error": str(e), "exit_code": 1}

        return result

    async def _do_call(self, session, tool_name: str, arguments: Dict) -> Dict:
        """Execute a single MCP tool call and return result dict."""
        result = await session.call_tool(tool_name, arguments)
        output_parts = []
        images = []
        for content in result.content:
            if hasattr(content, 'text'):
                output_parts.append(content.text)
            elif getattr(content, 'type', '') == 'image' and hasattr(content, 'data'):
                # Image content (e.g. Playwright screenshots)
                mime = getattr(content, 'mimeType', 'image/png')
                images.append({"data": content.data, "mimeType": mime})
                output_parts.append(f"[Screenshot captured ({mime})]")
            elif hasattr(content, 'data'):
                output_parts.append(str(content.data))

        output = "\n".join(output_parts)
        is_error = getattr(result, 'isError', False)

        result_dict = {
            "stdout": output if not is_error else "",
            "stderr": output if is_error else "",
            "exit_code": 1 if is_error else 0,
        }
        if is_error and output:
            result_dict["untrusted_content"] = True
        if images:
            result_dict["images"] = images
        return result_dict

    async def _reconnect_builtin(self, server_id: str) -> bool:
        """Tear down and reconnect a crashed builtin MCP server."""
        import sys
        from src.builtin_mcp import _BUILTIN_SERVERS, builtin_python_env

        if server_id not in _BUILTIN_SERVERS:
            return False

        script_rel, name = _BUILTIN_SERVERS[server_id]
        base_dir = get_app_root()
        script_path = os.path.join(base_dir, script_rel)

        # Clean up old connection
        await self.disconnect_server(server_id)

        try:
            ok = await self.connect_server(
                server_id=server_id,
                name=name,
                transport="stdio",
                command=sys.executable,
                args=[script_path],
                env=builtin_python_env(base_dir, server_id=server_id),
                describe_env_identity=False,
            )
            if ok:
                logger.info(f"Reconnected builtin MCP server: {name}")
            return ok
        except Exception as e:
            logger.error(f"Failed to reconnect builtin MCP server {name}: {e}")
            return False

    def get_all_openai_schemas(self, disabled_map: Optional[Dict[str, set]] = None) -> List[Dict]:
        """Return all MCP tools in OpenAI function-calling format.

        Tool names are namespaced as mcp__{server_id}__{tool_name}.
        disabled_map: optional {server_id: set_of_disabled_tool_names} to filter out.
        """
        schemas = []
        for server_id, tools in self._tools.items():
            # Skip builtin Python servers — they use the code-block tool format
            # But include NPX-based builtins (like browser) which need function calling
            # Builtin email tools participate in the native Qwen contract.
            # They were historically omitted with the other Python-backed
            # tools because legacy models used text wrappers, but omitting
            # their schemas makes qualified email calls impossible to select.
            if self.is_builtin(server_id) and server_id not in {"builtin_browser", "email"}:
                continue
            conn = self._connections.get(server_id, {})
            server_name = conn.get("name", server_id)
            disabled = (disabled_map or {}).get(server_id, set())

            identity = conn.get("identity", "")
            label = f"{server_name} ({identity})" if identity else server_name

            for tool in tools:
                if tool["name"] in disabled:
                    continue
                qualified = f"mcp__{server_id}__{tool['name']}"
                schema = {
                    "type": "function",
                    "function": {
                        "name": qualified,
                        "description": f"[MCP:{label}] {tool['description']}",
                        "parameters": tool.get("input_schema", {"type": "object", "properties": {}}),
                    },
                }
                schemas.append(schema)

        return schemas

    def get_all_tools(self, disabled_map: Optional[Dict[str, set]] = None) -> List[Dict]:
        """Return a flat list of all discovered tools with server info."""
        result = []
        for server_id, tools in self._tools.items():
            conn = self._connections.get(server_id, {})
            disabled = (disabled_map or {}).get(server_id, set())
            for tool in tools:
                result.append({
                    "server_id": server_id,
                    "server_name": conn.get("name", server_id),
                    "name": tool["name"],
                    "qualified_name": f"mcp__{server_id}__{tool['name']}",
                    "description": tool.get("description", ""),
                    "input_schema": tool.get("input_schema") or {},
                    "is_disabled": tool["name"] in disabled,
                })
        return result

    def capability_catalog_snapshot(self, disabled_map: Optional[Mapping[str, set]] = None) -> Dict[str, Any]:
        """Capture detached discovery and actual backend identity metadata.

        Call synchronously on this manager's owning event-loop thread. There
        are no awaits in this capture. An omitted disabled map reads the current
        persisted server and tool disablement; an explicit map bypasses that read.
        Invalid configuration raises rather than asserting enabled metadata.
        Inventory/cache generation is distinct from each backend's connection
        incarnation.
        Discovery, annotations and this snapshot confer no execution authority.
        Include every discovered tool, even those omitted from native prompts.
        """
        from copy import deepcopy
        import hashlib

        disabled_servers = set()
        if disabled_map is None:
            db = SessionLocal()
            try:
                disabled_map = {}
                for server in db.query(McpServer).all():
                    if server.is_enabled is not True:
                        disabled_servers.add(server.id)
                    names = json.loads(server.disabled_tools) if server.disabled_tools else []
                    if not isinstance(names, list) or any(type(name) is not str for name in names):
                        raise ValueError("Invalid persisted MCP disabled tools")
                    disabled_map[server.id] = set(names)
            finally:
                db.close()
        if not isinstance(disabled_map, Mapping):
            raise ValueError("Effective MCP disabled map must be a mapping")
        effective = {}
        for server, names in disabled_map.items():
            if (type(server) is not str or not isinstance(names, (set, frozenset, list, tuple))
                    or any(type(name) is not str for name in names)):
                raise ValueError("Invalid effective MCP disabled tools")
            effective[server] = frozenset(names)
        configuration = {
            "disabled_servers": sorted(disabled_servers),
            "disabled_tools": {server: sorted(names) for server, names in effective.items()},
        }
        configuration_id = hashlib.sha256(json.dumps(
            configuration,
            sort_keys=True, separators=(",", ":"), ensure_ascii=True,
        ).encode("utf-8")).hexdigest()
        rows, rejections = [], []
        # This metadata capture contains malformed remote rows independently.
        # Existing get_all_tools/discovery/execution semantics stay with their
        # current callers. No invalid name is normalized or rewritten here.
        index = 0
        for server_id, tools in self._tools.items():
            if not isinstance(tools, (list, tuple)):
                rejections.append({"index": index, "reason": "invalid-source"})
                index += 1
                continue
            for tool in tools:
                try:
                    name = tool["name"]
                    schema = tool.get("input_schema")
                    row = {
                        "server_id": server_id, "name": name,
                        "server_name": deepcopy(self._connections.get(server_id, {}).get("name", server_id)),
                        "qualified_name": f"mcp__{server_id}__{name}",
                        "description": deepcopy(tool.get("description", "")),
                        "input_schema": deepcopy(schema if schema is not None else {}),
                        "is_disabled": server_id in disabled_servers or name in effective.get(server_id, ()),
                    }
                    try:
                        binding = self.resource_identity(row["qualified_name"])
                    except Exception:
                        binding = None
                        rejections.append({"index": index, "reason": "binding-unavailable"})
                    row["backend_binding"] = binding.to_dict() if binding else None
                    rows.append(row)
                except Exception:
                    # Retain a representable identity as an invalid contract so
                    # even a broken duplicate cannot select a competing row.
                    name = tool.get("name") if isinstance(tool, dict) else None
                    rows.append({"server_id": server_id, "name": name,
                                 "qualified_name": f"mcp__{server_id}__{name}"})
                    rejections.append({"index": index, "reason": "capture-failed"})
                index += 1
        return {"generation": self._generation, "configuration_id": configuration_id,
                "tools": rows, "rejections": rejections}

    def plan_mode_blocked_mcp(self) -> Tuple[Dict[str, Set[str]], Set[str]]:
        """Plan mode: block every MCP tool that isn't clearly read-only.

        Returns (disabled_map, qualified_names):
          - disabled_map: {server_id: {tool_name, ...}} to hide write tools from
            the prompt/schemas (merged into the existing mcp_disabled_map).
          - qualified_names: {"mcp__<server>__<tool>", ...} for runtime rejection
            in execute_tool_block (which matches the qualified name).
        """
        disabled_map: Dict[str, Set[str]] = {}
        qualified: Set[str] = set()
        for server_id, tools in self._tools.items():
            for tool in tools:
                if not mcp_tool_is_readonly(tool):
                    disabled_map.setdefault(server_id, set()).add(tool["name"])
                    qualified.add(f"mcp__{server_id}__{tool['name']}")
        return disabled_map, qualified

    @staticmethod
    def is_builtin(server_id: str) -> bool:
        """Check if a server is a built-in (auto-registered) server."""
        if not isinstance(server_id, str):
            return False
        return server_id.startswith("builtin_") or server_id in {
            "image_gen",
            "memory",
            "rag",
            "email",
        }

    def get_server_status(self, server_id: str) -> Dict:
        """Get connection status for a server."""
        return self._connections.get(server_id, {"status": "disconnected"})

    def get_all_statuses(self) -> Dict[str, Dict]:
        """Get connection statuses for all servers."""
        return dict(self._connections)

    _cached_prompt_desc = None
    _cached_prompt_desc_key = None

    def get_tool_descriptions_for_prompt(
        self,
        disabled_map: Optional[Dict[str, set]] = None,
        allowed_names: Optional[set[str]] = None,
    ) -> str:
        """Generate MCP descriptions, optionally limited to selected tools.

        The native schema path already supports per-turn tool selection. Keep
        this untrusted prose catalog in the same contract; otherwise a model
        can see and emit a tool that was deliberately removed from its schema.
        ``allowed_names`` accepts either qualified MCP names or server-local
        names for callers that still use legacy tool selection.
        """
        cache_key = (
            frozenset((k, frozenset(v)) for k, v in (disabled_map or {}).items()),
            len(self._tools),
            self._generation,
            frozenset(allowed_names) if allowed_names is not None else None,
        )
        if self._cached_prompt_desc is not None and self._cached_prompt_desc_key == cache_key:
            return self._cached_prompt_desc
        tools = self.get_all_tools(disabled_map)
        if not tools:
            return ""

        lines = ["\n\nYou also have access to external MCP tool servers. These tools are called via native function calling:"]
        by_server = {}
        for t in tools:
            # Skip builtin Python servers that are already in the agent prompt.
            # Email is an exception: it also participates in native MCP schemas,
            # so the prose catalog must expose the same surface.
            if self.is_builtin(t["server_id"]) and t["server_id"] not in {"builtin_browser", "email"}:
                continue
            if t.get("is_disabled"):
                continue
            sn = t["server_name"]
            if sn not in by_server:
                by_server[sn] = []
            by_server[sn].append(t)

        if not by_server:
            return ""

        for server_name, server_tools in by_server.items():
            # Include identity (e.g. email address) if available
            sid = server_tools[0]["server_id"] if server_tools else ""
            identity = self._connections.get(sid, {}).get("identity", "")
            label = f"{server_name} ({identity})" if identity else server_name
            lines.append(f"\n**{label}:**")
            for t in server_tools:
                qualified = f"mcp__{t['server_id']}__{t['name']}"
                if allowed_names is not None and not (
                    t["name"] in allowed_names or qualified in allowed_names
                ):
                    continue
                # Truncate long descriptions
                desc = t['description'][:120] + '...' if len(t['description']) > 120 else t['description']
                # Include the tool's declared inputs so the model calls it with
                # real argument names instead of guessing from the description
                # alone (issue #2509).
                args_hint = _format_mcp_params(t.get("input_schema"))
                lines.append(f"  - {t['qualified_name']}: {desc}{args_hint}")

        result = "\n".join(lines)
        self._cached_prompt_desc = result
        self._cached_prompt_desc_key = cache_key
        return result
