"""App-only proxy. Resolve a trusted Compose service, never a user-supplied destination."""
import asyncio
from contextlib import suppress
from email.header import decode_header, make_header
from html import escape
import ipaddress
import json
import os
import re
import subprocess

from aiohttp import ClientError, ClientSession, ClientTimeout, DummyCookieJar, web
from yarl import URL

import app_catalog
from app_sessions import AppSessions
import routes
import workers

DIRECTORY = "8699"
SAFE = {"Cache-Control": "no-store", "Referrer-Policy": "same-origin",
        "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY"}
METHODS = {"GET", "HEAD", "POST", "PATCH", "PUT", "DELETE"}


def catalog(host, *, public=False, admin=False, origin=None):
    entries = []
    for port, wid in routes._read(workers.STATE).items():
        if wid is None:
            continue
        try:
            row = workers.describe(workers.load(wid))
        except (OSError, ValueError):
            continue
        if row["base_template"] in workers.STANDALONE:
            path = routes.slug(workers.STATE, wid) or port
            row["url"] = f"{origin or 'https://' + host}/apps/{path}/" if public else f"https://{host}:{port}/"
            entries.append(row)
    html = app_catalog.render(entries)
    if public:
        controls = ('<form class="account" method="post" action="/_entry/logout">'
                    '<a href="/">Open Odysseus ↗</a>'
                    '<button type="submit">Sign out of gateway</button></form>')
        if admin:
            controls = ('<nav class="account"><a href="/">Open Odysseus ↗</a>'
                        '<a href="/_workers/">Manage workers ↗</a></nav>')
        html = html.replace("</main>", controls + "</main>")
    return web.Response(text=html, content_type="text/html", headers={
        **SAFE, "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
        "frame-ancestors 'none'; form-action 'self'; base-uri 'none'"})


def destination(port):
    wid = routes._read(workers.STATE).get(port)
    if not wid:
        raise web.HTTPNotFound()
    record = workers.load(wid)
    if workers.is_stopped(wid):
        raise web.HTTPServiceUnavailable(text="This app is stopped. Resume it in Workers.")
    template = workers.base_template(record)
    if template not in workers.STANDALONE:
        raise web.HTTPNotFound()
    if workers.portable() and not workers.native_linux():
        return f"http://aw-{wid}-view:8081", template
    role = "site" if template == "modern-web" else "app"
    project = "aw-" + wid
    # Read only the running state, two Compose labels and the app-side IP.
    fmt = ('{{.State.Running}} {{index .Config.Labels "com.docker.compose.project"}} '
           '{{index .Config.Labels "com.docker.compose.service"}} '
           '{{with index .NetworkSettings.Networks "' + project + '_lab"}}{{.IPAddress}}{{end}}')
    parts = subprocess.check_output(["docker", "inspect", "--type=container", "--format", fmt,
                                     f"{project}-{role}-1"], text=True, stderr=subprocess.DEVNULL,
                                    timeout=5).strip().split()
    if len(parts) != 4 or parts[:3] != ["true", project, role]:
        raise web.HTTPServiceUnavailable(text="The app is starting or stopped.")
    addr = ipaddress.IPv4Address(parts[-1])
    if not addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_unspecified:
        raise web.HTTPServiceUnavailable()
    return f"http://{addr}:{8000 if template == 'guestbook' else 8080}", template


def origin_check(req, origin):
    if req.headers.getall("Origin", []) not in ([], [origin]):
        raise web.HTTPForbidden()
    if req.method not in ("HEAD", "GET") and req.headers.get("Origin") != origin:
        raise web.HTTPForbidden()


async def proxy(req, port, path, *, session, frame=None, sessions=None):
    if (not path.startswith("/") or path.startswith("//") or "\\" in path or
            req.headers.get("Upgrade") or req.headers.get("Content-Encoding")):
        raise web.HTTPBadRequest()
    headers = {**SAFE, "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; "
               "img-src 'self' data:; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"}
    if frame:
        # An opaque-origin document can read only its own app, identified by the
        # ephemeral frame capability. Only the app's own cookie jar reaches its backend.
        headers.pop("X-Frame-Options")
        headers.update({
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "sandbox allow-scripts allow-forms allow-downloads; "
            f"default-src 'none'; script-src {frame}; connect-src {frame}; "
            f"style-src {frame} 'unsafe-inline'; img-src {frame} data:; font-src {frame}; "
            f"form-action {frame}; base-uri 'none'; frame-ancestors 'self'",
            "Access-Control-Allow-Origin": "null",
            "Access-Control-Allow-Headers": "Content-Type, Authorization, X-CSRF-Token, X-CSRFToken, X-XSRF-Token",
            "Access-Control-Allow-Credentials": "true",
            "Access-Control-Allow-Methods": "GET, HEAD, POST, PATCH, PUT, DELETE",
        })
        if req.method == "OPTIONS":
            return web.Response(status=204, headers=headers)
    if req.method not in METHODS:
        raise web.HTTPMethodNotAllowed(req.method, METHODS)
    try:
        base, template = await asyncio.to_thread(destination, port)
        out = {"Host": "app.test", "Accept-Encoding": "identity"}
        if workers.portable() and not workers.native_linux():
            # Recheck ownership before adding a key. Never follow upstream redirects.
            if base != f"http://aw-{session.wid}-view:8081":
                raise web.HTTPGone()
            out["X-Worker-Route"] = workers.load(session.wid)["key"]
        for name in ("Accept", "Content-Type", "X-CSRF-Token", "X-CSRFToken", "X-XSRF-Token"):
            if name in req.headers:
                out[name] = req.headers[name]
        # Only explicitly supplied app bearer tokens and the backend's own
        # session cookies may cross this boundary. Browser cookies never do.
        auth = req.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            out["Authorization"] = auth
        app_url = URL("https://app.test"+path, encoded=True)
        cookies = session.jar.filter_cookies(app_url)
        if cookies:
            out["Cookie"] = cookies.output(header="", sep=";").strip()
        body = await req.read() if req.can_read_body else None
        async with ClientSession(cookie_jar=DummyCookieJar(), trust_env=False,
                                 timeout=ClientTimeout(total=60, sock_connect=4)) as client:
            async with client.request(req.method, URL(base + path, encoded=True), headers=out,
                                      data=body, allow_redirects=False) as r:
                headers["Content-Type"] = r.headers.get("Content-Type", "application/octet-stream")
                if r.cookies:
                    session.jar.update_cookies(r.cookies, app_url)
                    if len(session.jar) > 64:
                        session.jar.clear()
                        raise web.HTTPBadGateway(text="Too many app cookies.")
                location = r.headers.get("Location")
                if location and 300 <= r.status < 400:
                    redirect = app_url.join(URL(location))
                    # Backends see HTTP at the internal hop, even for an HTTPS app link.
                    if (redirect.origin() not in (app_url.origin(), URL("http://app.test"))
                            or redirect.user is not None or "\\" in location):
                        raise web.HTTPBadGateway(text="Use an in-app sign-in flow.")
                    headers["Location"] = (frame or "/") + redirect.raw_path_qs.lstrip("/")
                if template == "guestbook" and frame and r.content_type == "text/html":
                    body = (await r.read()).replace(b'action="/"', b'action="./"')
                    return web.Response(status=r.status, body=body, headers=headers)
                response = web.StreamResponse(status=r.status, headers=headers)
                if sessions:
                    sessions.set_cookie(response, session)
                await response.prepare(req)
                async for data in r.content.iter_chunked(65536):
                    await response.write(data)
                return response
    except (ValueError, OSError, subprocess.SubprocessError, ClientError):
        raise web.HTTPServiceUnavailable(text="App unavailable. Check its worker and try again.") from None


async def dispatch(req, host, port, sessions):
    origin_check(req, f"https://{host}:{port}")
    if port == DIRECTORY:
        if req.method in {"GET", "HEAD"} and req.path in ("/", "/apps/"):
            return catalog(host)
        raise web.HTTPNotFound()
    action = {"/_access/login": "login", "/_access/logout": "logout"}.get(req.path)
    result = await sessions.authorize(req, port, "/", action)
    if isinstance(result, web.StreamResponse):
        return result
    return await proxy(req, port, req.raw_path, session=result, sessions=sessions)


def application(settings):
    host = settings["host"].split(":")[0]
    tailnet = AppSessions(workers.STATE)
    lan = AppSessions(workers.STATE)

    async def handle(req):
        identity = str(make_header(decode_header(req.headers.get("Tailscale-User-Login", ""))))
        name, _, port = req.headers.get("X-Forwarded-Host", req.host).rpartition(":")
        if (not identity or identity != settings["login"] or name != host
                or req.headers.get("X-Forwarded-Proto") != "https"
                or port not in (DIRECTORY, *routes.PORTS)):
            raise web.HTTPForbidden()
        return await dispatch(req, host, port, tailnet)

    async def local_sites(app):
        import lan_apps
        async def local(req, ip, port):
            return await dispatch(req, ip, port, lan)
        task = asyncio.create_task(lan_apps.watch(workers.STATE, local))
        yield
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    app = web.Application(client_max_size=8 << 20)
    app.cleanup_ctx.append(local_sites)
    app.router.add_route("*", "/{rest:.*}", handle)
    return app


if __name__ == "__main__":
    os.umask(0o077)
    settings = json.loads((workers.STATE / "portal.conf").read_text())
    web.run_app(application(settings), path=routes.SOCKET, access_log=None, shutdown_timeout=5)
