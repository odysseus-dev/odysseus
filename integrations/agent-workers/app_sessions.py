"""App sign-in sessions are independent of the owner gate and Odysseus."""
import asyncio
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import secrets
import time
from urllib.parse import parse_qs

from aiohttp import CookieJar, web

import app_access
import app_login
import gate
import routes
import workers

TTL = 8 * 60 * 60
MAX_SESSIONS = 512
PASSWORD_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="app-password")


@dataclass
class Session:
    wid: str
    port: str
    revision: str
    expires: float
    sid: str = field(default_factory=lambda: secrets.token_urlsafe(32), repr=False)
    # The actual app's session cookies remain server-side and never share the
    # browser cookie namespace used by the agent, catalog or other apps.
    jar: CookieJar = field(default_factory=CookieJar, repr=False)


class AppSessions:
    def __init__(self, state, *, public=False, local_port=None):
        self.state = state
        self.prefix = "__Host-aw_share_" if public else "__Host-aw_link_"
        self.secure = local_port is None
        if not self.secure:
            self.prefix = f"aw_local_{local_port}_app_"
        self.sessions = OrderedDict()
        self.attempts = deque(maxlen=30)
        self.busy = asyncio.Semaphore(2)

    def current(self, sid, port):
        session = self.sessions.get(sid)
        if not session or session.port != port:
            return None
        if (session.expires <= time.monotonic() or routes._read(self.state).get(port) != session.wid
                or app_access.read(self.state, session.wid).revision != session.revision):
            self.sessions.pop(sid, None)
            return None
        return session

    def sign_out_all(self, req):
        for name, value in req.cookies.items():
            if name.startswith(self.prefix):
                self.sessions.pop(value, None)

    def _new(self, wid, port, policy):
        while len(self.sessions) >= MAX_SESSIONS:
            self.sessions.popitem(last=False)
        result = Session(wid, port, policy.revision, time.monotonic() + TTL)
        self.sessions[result.sid] = result
        return result

    def set_cookie(self, response, session):
        response.set_cookie(self.prefix + session.port, session.sid, path="/", secure=self.secure,
                            httponly=True, samesite="Lax")

    async def authorize(self, req, port, home, action=None):
        """Returns a Session or the response to send instead of exposing an app."""
        wid = routes._read(self.state).get(port)
        if not wid:
            raise web.HTTPNotFound()
        key = self.prefix + port
        sid = req.cookies.get(key)
        current = self.current(sid, port)
        if action == "logout":
            if req.method in ("GET", "HEAD"):
                if not current:
                    raise web.HTTPSeeOther(location=home, headers=gate.HEADERS)
                name = workers.names(workers.load(wid))["app_name"]
                return web.Response(text=app_login.render_logout(name, home),
                                    content_type="text/html", headers=gate.HEADERS)
            if req.method != "POST":
                raise web.HTTPMethodNotAllowed(req.method, ["GET", "HEAD", "POST"])
            if current:
                self.sessions.pop(sid, None)
            result = web.Response(status=303, headers={**gate.HEADERS, "Location": home})
            result.del_cookie(key, secure=self.secure, httponly=True, path="/")
            return result
        policy = app_access.read(self.state, wid)
        if policy.mode == "unset":
            raise web.HTTPForbidden(text="The owner must configure access before this app can open.",
                                    headers=gate.HEADERS)
        if workers.is_stopped(wid):
            raise web.HTTPServiceUnavailable(text="This app is stopped.", headers=gate.HEADERS)
        if action is None and current and current.revision == policy.revision:
            return current
        if policy.mode in ("builtin", "public"):
            if action:
                raise web.HTTPNotFound()
            return self._new(wid, port, policy)

        def prompt(status=200, message=""):
            headers = dict(gate.HEADERS)
            if status == 429:
                headers["Retry-After"] = "60"
            name = workers.names(workers.load(wid))["app_name"]
            body = app_login.render(name, home + "_access/login", error=message)
            return web.Response(status=status, text=body, content_type="text/html", headers=headers)

        if action != "login":
            if req.method in {"GET", "HEAD"} and req.path.rstrip("/") == home.rstrip("/"):
                return prompt()
            raise web.HTTPUnauthorized(text="Sign in to this app first.", headers=gate.HEADERS)
        if req.method != "POST":
            raise web.HTTPMethodNotAllowed(req.method, ["POST"])
        if req.content_type != "application/x-www-form-urlencoded" or "Content-Encoding" in req.headers:
            raise web.HTTPUnsupportedMediaType()
        raw = await req.clone(client_max_size=2048).read()
        try:
            data = parse_qs(raw.decode("ascii"), keep_blank_values=True, max_num_fields=2, errors="strict")
        except ValueError:
            raise web.HTTPBadRequest() from None
        if set(data) != {"password"} or len(data["password"]) != 1:
            raise web.HTTPBadRequest()

        now = time.monotonic()
        peer = gate._client(req) or req.remote
        while self.attempts and self.attempts[0][0] < now - 60:
            self.attempts.popleft()
        if (self.busy.locked() or len(self.attempts) >= self.attempts.maxlen or
                sum(p == peer and w == wid for _, p, w in self.attempts) >= 5):
            return prompt(429, "Too many sign-in attempts. Try again in a minute.")
        pending = (now, peer, wid)
        self.attempts.append(pending)
        async with self.busy:
            good = await asyncio.get_running_loop().run_in_executor(
                PASSWORD_POOL, app_access.verify, policy, data["password"][0])
        if not good:
            return prompt(401, "Incorrect app password. Try again.")
        if pending in self.attempts:
            self.attempts.remove(pending)
        if (app_access.read(self.state, wid).revision != policy.revision
                or routes._read(self.state).get(port) != wid):
            raise web.HTTPConflict(text="App access changed. Reload and sign in again.")
        if current:
            self.sessions.pop(sid, None)
        result = web.Response(status=303, headers={**gate.HEADERS, "Location": home})
        self.set_cookie(result, self._new(wid, port, policy))
        return result
