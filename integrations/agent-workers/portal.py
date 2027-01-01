"""Private Tailscale Serve endpoint for the Odysseus shell and live worker controls."""

import asyncio
import collections
from contextlib import asynccontextmanager, suppress
from email.header import decode_header, make_header
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import time

from aiohttp import BasicAuth, ClientSession, ClientTimeout, DummyCookieJar, WSMsgType, web
from multidict import CIMultiDict
from yarl import URL
from connect import CONTAINER, NATIVE
import workers

PREFIX = "/_workers/"
ACTION_SOCKET = "/run/agent-workers/actions.sock"
PANEL = Path(__file__).resolve().parent / "panel"
COOKIE = "__Host-aw_portal"
UPSTREAM = "http://127.0.0.1:7011"
RELAY = ["-I", "-u", (CONTAINER / "relay.py").as_posix()]
SKIP = {"connection", "upgrade", "keep-alive", "transfer-encoding", "content-length",
        "proxy-authorization", "proxy-authenticate", "trailer", "te", "set-cookie", "cookie"}


def local_options(settings):
    """Read legacy and current standalone portal settings. Never accept a remote upstream."""
    native = settings.get("native", False)
    port = settings.get("upstream_port", 7000 if native else 7011)
    if type(native) is not bool or type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Choose a local Odysseus port between 1 and 65535 and a valid relay mode.")
    return {"upstream": f"http://127.0.0.1:{port}", "native": native}


class Portal:
    cookie_name = COOKIE
    secure_cookies = True
    inject_workers = True
    strict_admin = False

    def __init__(self, hostname, login, upstream=UPSTREAM, *, native=False):
        self.host = hostname
        self.origin = "https://" + hostname
        self.login = login
        self.upstream = upstream
        self.relay = ["-I", "-u", (NATIVE / "relay.py").as_posix()] if native else RELAY
        self.sessions = collections.OrderedDict()
        self.failed = collections.deque(maxlen=5)
        self.connect_lock = asyncio.Lock()
        self.access_lock = asyncio.Lock()

    async def lifecycle(self, app):
        async with ClientSession(cookie_jar=DummyCookieJar(), auto_decompress=False,
                                 timeout=ClientTimeout(total=None, sock_connect=8),
                                 trust_env=False) as client:
            self.client = client
            yield

    def application(self):
        app = web.Application(client_max_size=4096)
        app.cleanup_ctx.append(self.lifecycle)
        app.router.add_route("*", "/{rest:.*}", self.handle)
        return app

    async def handle(self, req):
        # Only tailscaled can reach this Unix socket. Verify its injected identity
        # and the original browser host. Funnel requests have no user identity.
        login = str(make_header(decode_header(req.headers.get("Tailscale-User-Login", ""))))
        if (not self.login or login != self.login
                or req.headers.get("X-Forwarded-Host", req.host) != self.host
                or req.headers.get("X-Forwarded-Proto") != "https"):
            raise web.HTTPForbidden(text="This portal is private to its Tailscale owner.")
        ws = req.headers.get("Upgrade", "").lower() == "websocket"
        origin = req.headers.get("Origin")
        if (ws or req.method not in {"HEAD", "GET"} or origin) and origin != self.origin:
            raise web.HTTPForbidden(text="Open the workspace from the private portal.")
        # Keep the actual Odysseus session cookie on the server. Other web
        # services on this tailnet hostname must never receive it.
        sid = req.cookies.get(COOKIE)
        token = self.sessions.get(sid)
        auth = {"Cookie": f"odysseus_session={token}"} if token else {}
        try:
            if req.method == "GET" and req.path in ("/apps", "/apps/"):
                from app_gateway import catalog
                return catalog(self.host.split(":")[0])
            if req.path.startswith(PREFIX):
                return await self.panel(req, auth, ws)
            return await self.odysseus(req, auth, ws, sid)
        except (asyncio.TimeoutError, OSError):
            raise web.HTTPBadGateway(text="Service unavailable. Check the server logs.")

    async def panel(self, req, auth, ws, *, relay=False):
        path = req.path[len(PREFIX):]
        if req.method == "GET" and not ws and not path.startswith(("api/", "ws/")):
            target = (PANEL / (path or "index.html")).resolve()
            if not target.is_relative_to(PANEL) or not target.is_file():
                raise web.HTTPNotFound()
            return web.FileResponse(target, headers={
                "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                           "img-src 'self' data: blob:; connect-src 'self' " +
                                           ("wss://" if self.secure_cookies else "ws://") + self.host +
                                           "; frame-ancestors 'self'; object-src 'none'; base-uri 'none'",
            })
        if not auth or not await self.admin(auth, strict=relay):
            return web.json_response({"error": "Sign in to Odysseus as an administrator."}, status=403)
        if ws:
            match = re.fullmatch(r"ws/([a-f0-9]{24})/(browser|terminal)", path)
            if not match:
                raise web.HTTPNotFound()
            if workers.is_stopped(match[1]):
                raise web.HTTPConflict(text="Resume this worker first.")
            record = workers.load(match[1])
            base = await asyncio.to_thread(workers.url, record)
            dest = "/websockify" if match[2] == "browser" else "/v1/shell/ws"
            headers = {"Authorization": BasicAuth("worker", record["password"]).encode()}
            return await self.websocket(req, base + dest, headers, auth)
        try:
            if req.method == "GET" and path == "api/state":
                state = await self.agent_status(auth)
                result = {"workers": workers.worker_list(), "templates": workers.templates(),
                          "template_details": workers.template_details(), "agent": state[0]}
            elif req.method == "POST" and req.headers.get("X-Worker-Action") == "1" and req.content_type == "application/json":
                data = await req.json()
                if not isinstance(data, dict):
                    raise ValueError("Missing action parameters")
                result = await self.action(path, data, auth)
            else:
                raise web.HTTPForbidden()
            return web.json_response(result, headers={"Cache-Control": "no-store"})
        except ValueError as error:
            return web.json_response({"error": str(error)}, status=400)
        except RuntimeError as error:
            return web.json_response({"error": str(error)[:350]}, status=502)

    async def admin(self, auth, *, strict=False):
        async with self.client.get(self.upstream + "/api/auth/status", headers=auth,
                                   allow_redirects=False, auto_decompress=True, timeout=8) as r:
            if r.status != 200 or r.content_type != "application/json":
                return False
            obj = await r.json()
            if strict or self.strict_admin:
                return bool(obj.get("username") and obj.get("auth_enabled") is True
                            and obj.get("is_admin") is True and obj.get("authenticated", True) is True)
            return bool(obj.get("username") and obj.get("auth_enabled", True) and
                        (obj.get("is_admin") or obj.get("can_manage_settings")))

    async def local_action(self, req):
        """Only the root-only local socket accepts this narrowly scoped action relay."""
        if (not workers.funnel_workers() or not req.cookies.get("odysseus_session")
                or req.headers.get("Upgrade") or req.method != "POST"):
            raise web.HTTPForbidden()
        return await self.panel(req, {"Cookie": req.headers["Cookie"]}, False, relay=True)

    async def action_listener(self, app):
        service = web.Application(client_max_size=16384)
        service.router.add_post(PREFIX + "api/{action:.*}", self.local_action)
        runner = web.AppRunner(service, access_log=None, shutdown_timeout=5)
        await runner.setup()
        try:
            await web.UnixSite(runner, ACTION_SOCKET).start()
            yield
        finally:
            await runner.cleanup()

    async def agent_status(self, auth):
        async with self.client.get(self.upstream + "/api/mcp/servers", headers=auth,
                                   allow_redirects=False, auto_decompress=True, timeout=10) as r:
            if r.status != 200:
                return "unknown", None
            for server in await r.json():
                if server.get("command") == "python3" and server.get("args") == self.relay:
                    return server["status"], server["id"]
        return "unconfigured", None

    async def connect(self, auth):
        async with self.connect_lock:
            state, key = await self.agent_status(auth)
            if state == "connected":
                return {"agent": state}
            path = self.upstream + "/api/mcp/servers"
            if key and re.fullmatch("[a-zA-Z0-9_-]+", str(key)):
                path += f"/{key}/reconnect"
                data = {}
            elif state == "unconfigured":
                data = dict(name="Agent Workers", command="python3", transport="stdio",
                            args=json.dumps(self.relay), env="{}")
            else:
                raise ValueError("Check Odysseus MCP server settings.")
            async with self.client.post(path, data=data, headers=auth, allow_redirects=False,
                                        auto_decompress=True, timeout=35) as r:
                if not 200 <= r.status < 300:
                    raise ValueError(f"Odysseus refused the connection ({r.status}). Check Integrations.")
            return {"agent": (await self.agent_status(auth))[0]}

    async def action(self, path, data, auth):
        if path == "api/connect":
            return await self.connect(auth)
        if path == "api/start":
            result = await asyncio.to_thread(workers.start, data.get("template"))
            await workers.open_app(result)
            return result
        match = re.fullmatch(r"api/([a-f0-9]{24})/(internet|pause|open|rename|stop|resume|delete|publish|deploy|access)", path)
        if not match:
            raise web.HTTPNotFound()
        wid, action = match.groups()
        if action == "access":
            async with self.access_lock:
                if data.get("mode") == "password" and set(data) == {"mode", "password"}:
                    return await asyncio.to_thread(workers.configure_access, wid, "password", password=data["password"])
                if (data.get("mode") in ("builtin", "public") and set(data) == {"mode", "confirm"}
                        and data["confirm"] == wid):
                    return await asyncio.to_thread(workers.configure_access, wid, data["mode"], confirm=wid)
            raise ValueError("Set an app password or confirm built-in sign-in or public access for this worker.")
        if action == "publish":
            if type(data.get("enabled")) is not bool:
                raise ValueError("Choose whether to enable the app link.")
            return await asyncio.to_thread(workers.publish, wid, data["enabled"])
        if action == "deploy":
            return await asyncio.to_thread(workers.deploy, wid)
        if action == "rename":
            return await asyncio.to_thread(workers.rename, wid, data.get("name"), data.get("app_name"))
        if action in ("stop", "resume"):
            return await asyncio.to_thread(workers.stop if action == "stop" else workers.resume, wid)
        if action == "delete":
            if data.get("confirm") != wid:
                raise ValueError("Confirm the selected worker before deleting it.")
            # Admin action. Unlike the agent, the operator can delete a paused worker.
            await asyncio.to_thread(workers.delete, wid)
            return {"deleted": wid}
        if action == "internet":
            if "enabled" in data and "minutes" not in data and type(data["enabled"]) is bool:
                setting = "on" if data["enabled"] else 0
            elif "enabled" not in data and type(data.get("minutes")) is int:
                # An older open panel can only request a time-limited grant.
                setting = data["minutes"]
            else:
                raise ValueError("Choose whether internet access is on or off.")
            if setting:
                now = time.monotonic()
                if len(self.failed) >= 5 and now - self.failed[0] < 60:
                    raise ValueError("Please wait a minute before trying again.")
                value = str(data.get("password", "")).strip().encode()
                if not value or not hmac.compare_digest(value, workers.approval_code().encode()):
                    self.failed.append(now)
                    raise ValueError("Enter the code printed by the worker approval-code command.")
                self.failed.clear()
            expiry = workers.set_internet(wid, setting)
            return {"expires": expiry, "internet": expiry is None or expiry > 0}
        if action == "open":
            dest = workers.describe(workers.load(wid))["app_url"]
            async with workers.worker_session(wid) as session:
                result = await session.call_tool("browser_navigate", {"url": dest})
                if result.isError:
                    raise ValueError("The worker browser could not open the app.")
            return {"app_url": dest}
        if type(data.get("paused")) is not bool:
            raise ValueError("Choose pause or resume")
        workers.set_paused(wid, data["paused"])
        return {"paused": data["paused"]}

    async def websocket(self, req, address, headers, admin_auth=None, *, revoked=None):
        protocols = tuple(p.strip() for p in req.headers.get("Sec-WebSocket-Protocol", "").split(",") if p.strip())
        async with self.client.ws_connect(address, headers=headers, protocols=protocols,
                                          max_msg_size=32 << 20, heartbeat=30) as upstream:
            client = web.WebSocketResponse(protocols=[upstream.protocol] if upstream.protocol else [],
                                           heartbeat=30, max_msg_size=32 << 20)
            await client.prepare(req)

            async def copy(source, dest):
                async for msg in source:
                    if msg.type == WSMsgType.BINARY:
                        await dest.send_bytes(msg.data)
                    elif msg.type == WSMsgType.TEXT:
                        await dest.send_str(msg.data)
                    else:
                        break

            async def guard():
                while True:
                    await asyncio.sleep(30)
                    if callable(admin_auth):
                        if not await admin_auth():
                            return
                    elif not await self.admin(admin_auth):
                        return

            tasks = [asyncio.create_task(copy(client, upstream)), asyncio.create_task(copy(upstream, client))]
            if admin_auth:
                tasks.append(asyncio.create_task(guard()))
            if revoked:
                tasks.append(asyncio.create_task(revoked.wait()))
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await client.close()
            return client

    async def odysseus(self, req, auth, ws, sid):
        if not req.raw_path.startswith("/") or req.raw_path.startswith("//"):
            raise web.HTTPBadRequest()
        address = URL(self.upstream + req.raw_path, encoded=True)
        headers = CIMultiDict((k, v) for k, v in req.headers.items()
                             if k.lower() not in SKIP | {"host","origin","forwarded","accept-encoding"}
                             and not k.lower().startswith(("sec-websocket-", "tailscale-", "x-forwarded-")))
        headers.update(auth)
        headers["Accept-Encoding"] = "identity"
        if req.headers.get("Origin"):
            headers["Origin"] = self.upstream
        if ws:
            return await self.websocket(req, address, headers)
        data = req.content.iter_chunked(65536) if req.can_read_body else None
        async with self.client.request(req.method, address, headers=headers, data=data,
                                       allow_redirects=False) as r:
            out = CIMultiDict((k, v) for k, v in r.headers.items() if k.lower() not in SKIP)
            if out.get("Location","").startswith(self.upstream + "/"):
                out["Location"] = self.origin + out["Location"][len(self.upstream):]
            response = web.StreamResponse(status=r.status, headers=out)
            cookie = r.cookies.get("odysseus_session")
            if cookie is not None:
                self.sessions.pop(sid, None)
                if cookie.value:
                    if self.strict_admin and not await self.admin({"Cookie": "odysseus_session=" + cookie.value}):
                        return web.json_response({"error": "An Odysseus administrator account is required."},
                                                 status=403, headers={"Cache-Control": "no-store"})
                    if len(self.sessions) >= 128:
                        self.sessions.popitem(last=False)
                    key = secrets.token_urlsafe(32)
                    self.sessions[key] = cookie.value
                    response.set_cookie(self.cookie_name, key, secure=self.secure_cookies, httponly=True, samesite="Lax", path="/")
                else:
                    response.set_cookie(self.cookie_name, "", max_age=0, secure=self.secure_cookies, httponly=True, path="/")
            if self.inject_workers and req.path == "/" and r.status == 200 and r.content_type == "text/html":
                source = await r.read()
                asset = (b'<script defer src="/_workers/launcher.js?v=20270101workers1"></script>'
                         b'<script defer src="/_workers/browser-mode.js?v=20270101workers1"></script>')
                source = source.replace(b"</body>", asset + b"</body>", 1)
                for name in ("ETag", "Last-Modified"):
                    response.headers.pop(name, None)
                response.headers["Cache-Control"] = "no-store"
                await response.prepare(req)
                await response.write(source)
            else:
                await response.prepare(req)
                async for chunk in r.content.iter_chunked(65536):
                    await response.write(chunk)
            return response


if __name__ == "__main__":
    settings = json.loads((workers.STATE / "portal.conf").read_text())
    portal = Portal(settings["host"], settings["login"], **local_options(settings))
    os.umask(0o077)
    app = portal.application()
    app.cleanup_ctx.append(portal.action_listener)
    web.run_app(app, path="/run/agent-workers/portal.sock", access_log=None, shutdown_timeout=5)
