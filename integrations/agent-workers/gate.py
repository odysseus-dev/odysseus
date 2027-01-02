"""One independent owner password and in-memory sessions for the public entrance."""

from collections import OrderedDict, deque
import hashlib
import hmac
from ipaddress import ip_address
import os
from pathlib import Path
import re
import secrets
import stat
from time import monotonic
from urllib.parse import parse_qs, urlsplit

from aiohttp import web


COOKIE = "__Host-aw_entry"
LOGIN = "/_entry/login"
LOGOUT = "/_entry/logout"
TTL = 8 * 60 * 60
MAX_SESSIONS = 32
PER_CLIENT = 5
GLOBAL = 30
WINDOW = 60
HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "X-Robots-Tag": "noindex, nofollow",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
                               "base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
}


def _path(state):
    info = state.lstat()
    if not stat.S_ISDIR(info.st_mode) or (os.name == "posix" and
            (info.st_uid != os.geteuid() or info.st_mode & 0o022)):
        raise ValueError("Expected a private worker state directory.")
    return state / "public-password"


def _digest(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or
            (os.name == "posix" and (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600))):
        raise ValueError("The public password must be a private, unlinked file with mode 0600.")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as stream:
        if not os.path.samestat(info, os.fstat(fd)):
            raise ValueError("The public password file changed while opening it.")
        value = stream.read(45)
    if not re.fullmatch(rb"[A-Za-z0-9_-]{43}\n?", value):
        raise ValueError("Expected a generated public password file.")
    return hashlib.sha256(value.rstrip(b"\n")).digest()


def generate_password(state: Path) -> Path:
    """Create once, validating an existing file without changing its contents."""
    state.mkdir(mode=0o700, exist_ok=True)
    path = _path(state)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        _digest(path)
    else:
        with os.fdopen(fd, "wb") as stream:
            stream.write(secrets.token_urlsafe(32).encode("ascii") + b"\n")
            stream.flush()
            os.fsync(fd)
    return path


def _target(value):
    return value if re.fullmatch(r"/(?:apps/(?:(?:8[78][0-9]{2}|[a-z][a-z0-9-]{0,55})/)?)?", value) else "/"


def _client(request):
    # The trusted proxy appends its client to the right of any supplied entries.
    forwarded = request.headers.getall("X-Forwarded-For", [""])[-1]
    try:
        return ip_address(forwarded.rsplit(",", 1)[-1].strip())
    except ValueError:
        return None  # All requests without a usable address share one limit.


def _redirect(target):
    return web.Response(status=303, headers={**HEADERS, "Location": target})


class OwnerGate:
    def __init__(self, origin: str, state: Path):
        url = urlsplit(origin)
        if (url.scheme != "https" or not url.hostname or url.username is not None
                or url.path not in {"", "/"} or url.query or url.fragment):
            raise ValueError("Expected an HTTPS origin.")
        self.origin = "https://" + url.netloc.removesuffix(":443")
        self.digest = _digest(_path(state))
        self.sessions = OrderedDict()
        self.failed = deque(maxlen=GLOBAL)

    def active(self, session_id: str) -> bool:
        if self.sessions.get(session_id, 0) > monotonic():
            return True
        self.sessions.pop(session_id, None)
        return False

    def session(self, request) -> str | None:
        sid = request.cookies.get(COOKIE)
        return sid if sid and self.active(sid) else None

    def _check_post(self, request, allowed):
        if request.method != "POST":
            raise web.HTTPMethodNotAllowed(request.method, allowed, headers=HEADERS)
        if request.headers.getall("Origin", []) != [self.origin]:
            raise web.HTTPForbidden(headers=HEADERS)

    async def login(self, request) -> web.Response:
        target = _target(request.query.get("next", "/"))
        if request.method == "GET":
            return _redirect(target) if self.session(request) else _page(target)
        self._check_post(request, ("GET", "POST"))
        if request.content_type != "application/x-www-form-urlencoded" or "Content-Encoding" in request.headers:
            raise web.HTTPUnsupportedMediaType(headers=HEADERS)
        body = await request.clone(client_max_size=1024).read()
        try:
            fields = parse_qs(body.decode("ascii"), keep_blank_values=True, max_num_fields=4, errors="strict")
        except ValueError:
            raise web.HTTPBadRequest(headers=HEADERS) from None
        target = _target(fields.get("next", [target])[0])
        values = fields.get("password", [])
        peer, now = _client(request), monotonic()
        while self.failed and self.failed[0][0] <= now - WINDOW:
            self.failed.popleft()
        if len(self.failed) >= GLOBAL or sum(addr == peer for _, addr in self.failed) >= PER_CLIENT:
            return _page(target, 429, "Too many attempts. Try again in one minute.")
        if len(values) != 1 or not hmac.compare_digest(hashlib.sha256(values[0].encode()).digest(), self.digest):
            self.failed.append((now, peer))
            return _page(target, 401, "Incorrect password. Please try again.")

        self.sessions.pop(self.session(request), None)
        while len(self.sessions) >= MAX_SESSIONS:
            self.sessions.popitem(last=False)
        sid = secrets.token_urlsafe(32)
        self.sessions[sid] = now + TTL
        response = _redirect(target)
        response.set_cookie(COOKIE, sid, path="/", secure=True, httponly=True, samesite="Lax")
        return response

    async def logout(self, request) -> web.Response:
        self._check_post(request, ("POST",))
        self.sessions.pop(self.session(request), None)
        response = _redirect(LOGIN)
        response.set_cookie(COOKIE, "", path="/", secure=True, httponly=True, samesite="Lax", max_age=0)
        return response


def _page(target, status=200, message=""):
    headers = dict(HEADERS)
    if status == 429:
        headers["Retry-After"] = str(WINDOW)
    error = f'<p role="alert">{message}</p>' if message else ""
    html = _HTML.replace("{{target}}", target).replace("{{error}}", error)
    return web.Response(text=html, status=status, content_type="text/html", headers=headers)


_HTML = """<!doctype html>
<html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Owner sign-in · Odysseus</title>
<style>
* { box-sizing: border-box }
:root { color-scheme: light dark; --bg:#f7f7f2; --paper:#fff; --line:#dce4df; --ink:#173238;
  --muted:#536967; --teal:#086651; --soft:#e8f4ee; --error:#ad3636; --button:#086651 }
body { margin:0; display:grid; place-items:center; min-height:100vh; min-height:100svh;
  padding:22px; background:radial-gradient(ellipse at 50% 0%,var(--soft),transparent 65%),var(--bg);
  color:var(--ink); font:16px/1.5 system-ui,sans-serif }
main { width:min(100%,420px); padding:clamp(24px,7vw,40px); background:var(--paper);
  border:1px solid var(--line); border-radius:24px; box-shadow:0 16px 50px #18332e0a }
header,button { display:flex; align-items:center; gap:10px; font-weight:650 }
header { font-size:18px; letter-spacing:-.04em; margin-bottom:36px }
svg { width:20px; height:20px; stroke:currentColor; fill:none; stroke-width:1.6;
  stroke-linejoin:round; stroke-linecap:round }
header svg { color:var(--teal); width:34px; height:34px }
h1 { margin:0; font:500 36px/1.12 Georgia,serif; letter-spacing:-.04em }
p { color:var(--muted); margin:10px 0 26px; font-size:15px }
label { display:block; font-size:14px; font-weight:600 }
input,button { width:100%; font:inherit; padding:12px 14px; border-radius:11px }
input { margin-top:7px; background:var(--bg); color:var(--ink); border:1px solid var(--line) }
input:focus,button:focus-visible { outline:2px solid var(--teal); outline-offset:3px }
button { cursor:pointer; margin-top:20px; justify-content:center; border:0;
  color:white; background:var(--button); font-weight:600 }
button:hover { filter:brightness(1.1) }
[role=alert] { color:var(--error); font-size:14px; margin:10px 0 0 }
@media (prefers-color-scheme:dark) {
  :root { --bg:#101a1d; --paper:#18262a; --line:#354b4e; --ink:#f1f7f4; --muted:#adc2bd;
    --teal:#7bdbba; --soft:#15352f; --error:#ffafa8; --button:#08705c }
}
</style></head>
<body><main>
<header><svg aria-hidden="true" viewBox="0 0 32 32"><circle cx="16" cy="16" r="14"/>
<path d="m23 9-4.5 9.5L9 23l4.5-9.5zM13.5 13.5l5 5"/></svg>Odysseus</header>
<h1>Owner sign-in</h1>
<p>Enter your access password to continue.</p>
<form action="/_entry/login" method="post">
<input type="hidden" name="next" value="{{target}}">
<label for="password">Access password</label>
<input id="password" name="password" type="password" autocomplete="current-password" required autofocus>
{{error}}
<button type="submit">Continue <svg aria-hidden="true" viewBox="0 0 24 24">
<path d="M4 12h16m-7-7 7 7-7 7"/></svg></button>
</form></main></body></html>"""
