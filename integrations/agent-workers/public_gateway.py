"""Dedicated public entry point. Only this Unix socket is a Funnel target."""
import asyncio
from collections import OrderedDict, deque
from html import escape
import json
import os
import re
import secrets
import time
from urllib.parse import urlencode

from aiohttp import web, ClientError, ClientSession, ClientTimeout, UnixConnector

from app_gateway import SAFE, catalog, origin_check, proxy
from app_sessions import AppSessions
import gate
from portal import Portal, PREFIX, ACTION_SOCKET, UPSTREAM, local_options
import routes
from workers import STATE, load, names, funnel_workers

SOCKET = "/run/agent-worker-public/public.sock"
LINK = re.compile(r"/apps/(8[78][0-9]{2}|[a-z][a-z0-9-]{0,55})(?:/_access/(login|logout))?/?")
FRAME = re.compile(r"/_frame/([a-zA-Z0-9_-]{43})(/.*)")
LOGIN_FILES = {"/login", "/api/auth/status", "/api/auth/policy", "/api/version",
               "/static/js/spinner.js", "/static/js/theme.js", "/static/manifest.json",
               "/static/icons/odysseus-original-square-sail.svg", "/static/icons/icon-192.png"}


class PublicPortal(Portal):
    cookie_name = "__Host-aw_public"
    inject_workers = False

    def __init__(self, hostname, state=STATE, *, enable_workers=False, upstream=UPSTREAM, native=False):
        super().__init__(hostname, "", upstream, native=native)
        self.strict_admin = self.inject_workers = enable_workers
        self.gate = None if enable_workers else gate.OwnerGate(self.origin, state)
        self.attempts = deque(maxlen=gate.GLOBAL)
        self.live = {}
        self.apps = AppSessions(state, public=True)
        self.frames = OrderedDict()
        self.state = state

    async def websocket(self, req, address, headers, admin_auth=None):
        if self.gate:
            sid = self.gate.session(req)
            async def active():
                return self.gate.active(sid)
        else:
            sid = req.cookies.get(self.cookie_name)
            token = self.sessions.get(sid)
            async def active():
                return bool(token and self.sessions.get(sid) == token and
                            await self.admin({"Cookie": "odysseus_session=" + token}))
        if not sid or not await active():
            raise web.HTTPForbidden()
        revoked = asyncio.Event()
        sockets = self.live.setdefault(sid, set())
        sockets.add(revoked)
        try:
            return await super().websocket(req, address, headers, active, revoked=revoked)
        finally:
            sockets.discard(revoked)
            if not sockets:
                self.live.pop(sid, None)

    def disconnect(self, sid):
        for revoked in self.live.get(sid, ()):
            revoked.set()

    async def action(self, path, data, auth):
        # The public service has read-only storage. The portal repeats the admin
        # check on its own root-only socket and owns all changes to worker state.
        if not self.strict_admin or not re.fullmatch(r"api/(?:[a-f0-9]{24}/)?[a-z]+", path):
            raise web.HTTPNotFound()
        async with ClientSession(connector=UnixConnector(path=ACTION_SOCKET), trust_env=False,
                                 timeout=ClientTimeout(total=None, sock_connect=5)) as client:
            async with client.post("http://localhost" + PREFIX + path, json=data, allow_redirects=False,
                                   headers={**auth, "X-Worker-Action": "1"}) as result:
                if result.status in (200, 400, 502) and result.content_type == "application/json":
                    body = await result.json()
                    if result.status == 200:
                        return body
                    if result.status == 400:
                        raise ValueError(body["error"])
                    raise RuntimeError(body["error"])
                if result.status in (401, 403):
                    raise web.HTTPForbidden()
                raise web.HTTPBadGateway(text="The worker portal is unavailable.")

    async def admin_login(self, req, sid):
        if req.method != "POST" or req.content_type != "application/json":
            raise web.HTTPForbidden()
        peer, now = gate._client(req) or req.remote, time.monotonic()
        while self.attempts and self.attempts[0][0] <= now - gate.WINDOW:
            self.attempts.popleft()
        if (len(self.attempts) >= gate.GLOBAL or
                sum(addr == peer for _, addr in self.attempts) >= gate.PER_CLIENT):
            return web.json_response({"error": "Too many sign-in attempts. Try again in a minute."},
                                     status=429, headers={**SAFE, "Retry-After": str(gate.WINDOW)})
        attempt = (now, peer)
        self.attempts.append(attempt)
        response = await self.odysseus(req, {}, False, sid)
        if (response.status == 200 and self.cookie_name in response.cookies
                and response.cookies[self.cookie_name].value and attempt in self.attempts):
            self.attempts.remove(attempt)
        return response

    async def management(self, req, ws):
        sid = req.cookies.get(self.cookie_name)
        token = self.sessions.get(sid)
        auth = {"Cookie": "odysseus_session=" + token} if token else {}
        path = req.path
        if ws and req.headers.getall("Origin", []) != [self.origin]:
            raise web.HTTPForbidden()
        if path == "/api/auth/login" and not ws:
            return await self.admin_login(req, sid)
        if path in LOGIN_FILES and req.method in ("GET", "HEAD") and not ws:
            return await self.odysseus(req, auth, False, sid)
        if path.startswith(PREFIX + "api/") or path.startswith(PREFIX + "ws/"):
            return await self.panel(req, auth, ws)
        if path == "/_entry/login" and req.method == "GET":
            raise web.HTTPSeeOther(location="/login", headers=SAFE)
        if not auth or not await self.admin(auth):
            self.sessions.pop(sid, None)
            self.disconnect(sid)
            if not ws and req.method in ("GET", "HEAD") and path in ("/", "/apps", "/apps/", "/_workers", PREFIX):
                raise web.HTTPSeeOther(location="/login", headers=SAFE)
            raise web.HTTPUnauthorized(headers=SAFE)
        if path == "/_workers":
            raise web.HTTPSeeOther(location=PREFIX, headers=SAFE)
        if path.startswith(PREFIX):
            return await self.panel(req, auth, ws)
        if path in ("/apps", "/apps/") and req.method == "GET" and not ws:
            return catalog(self.host, public=True, admin=True, origin=self.origin)
        if path.startswith(("/apps/", "/_entry", "/_frame", "/_workers")):
            raise web.HTTPNotFound()
        if path == "/api/auth/logout" and req.method == "POST":
            self.sessions.pop(sid, None)
            self.disconnect(sid)
            self.apps.sign_out_all(req)
        return await self.odysseus(req, auth, ws, sid)

    def wrapper(self, port, session):
        wid = routes._read(self.state).get(port)
        if not wid or session.wid != wid:
            raise web.HTTPNotFound()
        title = escape(names(load(wid))["app_name"])
        token = secrets.token_urlsafe(32)
        while len(self.frames) >= 256:
            self.frames.popitem(last=False)
        self.frames[token] = (session.sid, port, time.monotonic() + 3600)
        # Serve each bundle inside an opaque-origin frame. The one-app token
        # authorizes relative assets and API calls without any login cookies.
        html = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
        <meta name="viewport" content="width=device-width,initial-scale=1"><title>{title}</title>
        <style>html,body{{margin:0;height:100%;overflow:hidden}}
        iframe{{display:block;width:100%;height:100%;height:100dvh;border:0}}</style></head>
        <body>
        <iframe title="{title}" referrerpolicy="no-referrer" sandbox="allow-scripts allow-forms allow-downloads"
         src="/_frame/{token}/"></iframe></body></html>"""
        response = web.Response(text=html, content_type="text/html", headers={
            **SAFE, "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
            "frame-src 'self'; form-action 'none'; frame-ancestors 'none'; base-uri 'none'"})
        self.apps.set_cookie(response, session)
        return response

    async def frame(self, req, token, path):
        item = self.frames.get(token)
        if not item:
            raise web.HTTPNotFound()
        sid, port, until = item
        session = self.apps.current(sid, port)
        if time.monotonic() >= until or not session:
            self.frames.pop(token, None)
            raise web.HTTPGone(text="App session expired. Refresh the app link to continue.")
        if req.headers.get("Origin") not in (None, "null", self.origin):
            raise web.HTTPForbidden()
        return await proxy(req, port, path, session=session, frame=f"{self.origin}/_frame/{token}/")

    async def handle(self, req):
        if (req.headers.get("X-Forwarded-Host", req.host) not in (self.host, self.host + ":443")
                or req.headers.get("X-Forwarded-Proto") != self.origin.split(":", 1)[0]
                or not req.raw_path.startswith("/") or req.raw_path.startswith("//")):
            raise web.HTTPForbidden()
        frame = FRAME.fullmatch(req.raw_path)
        if frame:
            return await self.frame(req, *frame.groups())
        origin_check(req, self.origin)
        ws = req.headers.get("Upgrade", "").lower() == "websocket"
        match = LINK.fullmatch(req.path)
        if match:
            if ws:
                raise web.HTTPForbidden()
            port = routes.resolve(self.state, match[1])
            if not port:
                raise web.HTTPNotFound()
            home = f"/apps/{match[1]}/"
            if not match[2] and req.method not in ("GET", "HEAD"):
                raise web.HTTPMethodNotAllowed(req.method, ["GET", "HEAD"])
            result = await self.apps.authorize(req, port, home, match[2])
            if isinstance(result, web.StreamResponse):
                return result
            return self.wrapper(port, result)
        if self.strict_admin:
            try:
                return await self.management(req, ws)
            except (asyncio.TimeoutError, OSError, ClientError):
                raise web.HTTPBadGateway(text="The portal is unavailable.") from None
        if req.path == "/_entry/login":
            return await self.gate.login(req)
        if req.path == "/_entry/logout":
            if req.method == "POST":
                self.disconnect(self.gate.session(req))
                self.sessions.pop(req.cookies.get(self.cookie_name), None)
                self.apps.sign_out_all(req)
            return await self.gate.logout(req)
        session = self.gate.session(req)
        if not session:
            if req.method != "GET" or ws or req.path.startswith(("/api/", "/_")):
                raise web.HTTPUnauthorized(headers=SAFE)
            dest = "/apps/" if req.path in ("/apps","/apps/") else "/"
            raise web.HTTPSeeOther(location="/_entry/login?" + urlencode({"next":dest}), headers=SAFE)
        if ws and req.headers.get("Origin") != self.origin:
            raise web.HTTPForbidden()
        if req.path.startswith(("/_workers", "/_frame", "/_entry")):
            raise web.HTTPNotFound()
        if req.path in ("/apps", "/apps/"):
            return catalog(self.host, public=True)
        if req.path.startswith("/apps/"):
            raise web.HTTPNotFound()
        sid = req.cookies.get(self.cookie_name)
        value = self.sessions.get(sid)
        auth = {"Cookie": f"odysseus_session={value}"} if value else {}
        try:
            return await self.odysseus(req, auth, ws, sid)
        except (OSError, ClientError):
            raise web.HTTPBadGateway(text="Odysseus is not available.") from None


if __name__ == "__main__":
    os.umask(0o077)
    settings = json.loads((STATE / "portal.conf").read_text())
    host = settings["host"].split(":")[0]
    portal = PublicPortal(host, enable_workers=funnel_workers(), **local_options(settings))
    web.run_app(portal.application(), path=SOCKET, access_log=None, shutdown_timeout=5)
