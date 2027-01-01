"""Optional, single-origin Workers entry point for Docker and native Odysseus."""
import os
from urllib.parse import urlsplit

from aiohttp import web
import app_login
from app_sessions import AppSessions
import gate
import portable_config
import portable_mcp
from portal import Portal
from public_gateway import PublicPortal
import template_store
import workers


class WorkerPortal(PublicPortal):
    # The sidecar owns its state. The systemd-only Unix action relay isn't needed.
    action = Portal.action
    agent_status = portable_mcp.agent_status
    connect = portable_mcp.connect

    def __init__(self):
        origin = portable_config.public_origin()
        address = urlsplit(origin)
        super().__init__(address.netloc, workers.STATE, enable_workers=True)
        self.upstream = portable_config.upstream()
        self.origin = origin
        self.secure_cookies = address.scheme == "https"
        if not self.secure_cookies:
            port = address.port or 80
            self.cookie_name = f"aw_local_{port}_portal"
            self.apps = AppSessions(self.state, public=True, local_port=port)

    async def handle(self, req):
        # Only a fixed external Host is accepted. Do not trust forwarded identity,
        # client address or protocol headers supplied by arbitrary callers.
        if req.headers.getall("Host", []) != [self.host]:
            raise web.HTTPForbidden(text="Use the configured Workers address.")
        headers = req.headers.copy()
        for name in set(headers):
            if name.lower().startswith(("x-forwarded-", "tailscale-")) or name.lower() == "forwarded":
                headers.popall(name, None)
        headers["X-Forwarded-Host"] = self.host
        headers["X-Forwarded-Proto"] = urlsplit(self.origin).scheme
        return await super().handle(req.clone(headers=headers))

    async def management(self, req, ws):
        # The upstream login page would offer a first-run form on this admin-only
        # gateway. Keep account creation on the original Odysseus listener.
        if req.path == "/login" and req.method == "GET" and not ws:
            async with self.client.get(self.upstream + "/api/auth/status", allow_redirects=False,
                                       auto_decompress=True, timeout=8) as response:
                if response.status == 200 and response.content_type == "application/json":
                    status = await response.json()
                    if isinstance(status, dict) and status.get("configured") is False:
                        link = portable_config.setup_link(self.origin, self.upstream)
                        return web.Response(text=app_login.render_setup(link), content_type="text/html",
                                            headers=gate.HEADERS)
        return await super().management(req, ws)

    async def lifecycle(self, app):
        async with portable_mcp.serve():
            async for _ in super().lifecycle(app):
                yield


def main():
    os.umask(0o077)
    if not workers.portable():
        raise SystemExit("Use docker-compose.workers.yml to start the manager.")
    portable_config.check_engine()
    state = workers.STATE
    state.mkdir(exist_ok=True, mode=0o700)
    if state.is_symlink():
        raise ValueError("Invalid state directory.")
    state.chmod(0o700)
    example = workers.ROOT / "examples/team-inbox"
    if not (workers.ROOT / "apps/custom/team-inbox").exists():
        template_store.install(workers.ROOT, example)
    workers.approval_code()
    portal = WorkerPortal()
    print(f"Open {portal.origin}/ after completing Odysseus setup.")
    host = "127.0.0.1" if workers.native_linux() else "0.0.0.0"
    web.run_app(portal.application(), host=host, port=int(os.getenv("AW_LISTEN_PORT", "7090")),
                access_log=None, shutdown_timeout=5)


if __name__ == "__main__":
    main()
