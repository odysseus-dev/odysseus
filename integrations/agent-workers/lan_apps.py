"""Optional, separately authenticated HTTPS listeners on one private LAN address."""

import asyncio
from base64 import b64encode
import hashlib
import hmac
from ipaddress import ip_address, IPv4Interface, IPv4Network
import json
import logging
import os
from pathlib import Path
import re
import secrets
import ssl
import stat
from tempfile import TemporaryDirectory

from aiohttp import web

from connect import require_trusted, run
import routes


DIRECTORY = "8699"
PRIVATE = tuple(map(IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))
LOG = logging.getLogger(__name__)
POLL = 1


def _interface(cidr):
    if not isinstance(cidr, str) or "/" not in cidr:
        raise ValueError("Specify the server's LAN IPv4 address with its subnet prefix.")
    address = IPv4Interface(cidr)
    network = address.network
    if (not any(network.subnet_of(block) for block in PRIVATE)
            or address.ip in (network.network_address, network.broadcast_address)):
        raise ValueError("Choose a private RFC1918 host address and subnet.")
    return address


def _private(path, directory=False):
    info = path.lstat()
    require_trusted(info, path)
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected(info.st_mode) or info.st_mode & 0o077:
        raise ValueError("LAN credentials and keys must be private to root.")


def prepare(state: Path, cidr_or_off: str):
    """Rotate the local certificate and password, or withdraw all LAN listeners."""
    if os.name != "posix" or os.geteuid() != 0:
        raise ValueError("Run sudo ./worker lan-apps ADDRESS/PREFIX or sudo ./worker lan-apps off.")
    require_trusted(state.lstat(), state)
    if state.is_symlink() or not state.is_dir():
        raise ValueError("Expected the private worker state directory.")
    folder = state / "lan-apps"
    folder.mkdir(mode=0o700, exist_ok=True)
    _private(folder, directory=True)
    credentials = folder / "credentials.conf"
    if cidr_or_off == "off":
        for path in (credentials, folder / "server.key", folder / "server.crt"):
            path.unlink(missing_ok=True)
        print("LAN app access disabled.")
        return

    address = _interface(cidr_or_off)
    devices = json.loads(run("ip", "-j", "-4", "addr", "show", "up"))
    if not any(item.get("local") == str(address.ip) and item.get("prefixlen") == address.network.prefixlen
               for device in devices for item in device.get("addr_info", [])):
        raise ValueError("Use an assigned LAN address and prefix from ip -4 addr show up.")
    with TemporaryDirectory(dir=folder) as tmp:
        cert, key = Path(tmp) / "server.crt", Path(tmp) / "server.key"
        run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-sha256",
            "-days", "365", "-subj", f"/CN={address.ip}", "-addext", f"subjectAltName=IP:{address.ip}",
            "-addext", "basicConstraints=critical,CA:FALSE", "-addext", "extendedKeyUsage=serverAuth",
            "-keyout", str(key), "-out", str(cert))
        fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert.read_text())).digest()
        settings = Path(tmp) / credentials.name
        settings.write_text(json.dumps({"address": str(address), "username": "owner",
                                        "password": secrets.token_urlsafe(32)}) + "\n")
        # The final rename signals a generation change to the service.
        for item in (key, cert, settings):
            item.chmod(0o600)
            item.replace(folder / item.name)
    print(f"LAN directory https://{address.ip}:{DIRECTORY}/")
    print("Check the server certificate SHA-256 fingerprint", fingerprint.hex(":").upper())
    print("Root-only login credentials", credentials)


def _settings(folder):
    try:
        _private(folder, directory=True)
        _private(folder / "credentials.conf")
        return (folder / "credentials.conf").read_bytes()
    except FileNotFoundError:
        return None


def _configure(folder, raw):
    info = json.loads(raw)
    address = _interface(info["address"])
    if info["username"] != "owner" or not re.fullmatch(r"[A-Za-z0-9_-]{43}", info["password"]):
        raise ValueError("Invalid local app credentials.")
    auth = b"Basic " + b64encode(("owner:" + info["password"]).encode("ascii"))
    cert, key = folder / "server.crt", folder / "server.key"
    _private(cert)
    _private(key)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    return address, auth, tls


async def _listen(address, auth, tls, port, dispatch):
    host = str(address.ip)

    async def handle(request):
        peer = request.transport.get_extra_info("peername") if request.transport else None
        if (not peer or ip_address(peer[0]) not in address.network
                or not request.raw_path.startswith("/")
                or request.headers.getall("Host", []) != [f"{host}:{port}"]):
            raise web.HTTPForbidden()
        supplied = request.headers.getall("Authorization", [])
        if len(supplied) != 1 or not hmac.compare_digest(supplied[0].encode(), auth):
            raise web.HTTPUnauthorized(headers={"WWW-Authenticate": 'Basic realm="Private apps"',
                                                "Cache-Control": "no-store"})
        headers = request.headers.copy()
        for name in list(headers):
            if name.lower().startswith(("tailscale-", "x-forwarded-")) or name.lower() in {
                "authorization", "proxy-authorization", "forwarded", "cookie",
            }:
                headers.popall(name, None)
        key = "__Host-aw_link_" + port
        token = request.cookies.get(key, "")
        if port != DIRECTORY and re.fullmatch("[a-zA-Z0-9_-]{43}", token):
            headers["Cookie"] = key + "=" + token
        return await dispatch(request.clone(headers=headers), host, port)

    app = web.Application()
    app.router.add_route("*", "/{rest:.*}", handle)
    runner = web.AppRunner(app, access_log=None, shutdown_timeout=.25, handler_cancellation=True)
    try:
        await runner.setup()
        await web.TCPSite(runner, host, int(port), ssl_context=tls).start()
    except BaseException:
        await runner.cleanup()
        raise
    return runner


async def watch(state: Path, dispatch):
    """Manage independent runners so withdrawing one port closes its active streams."""
    folder = state / "lan-apps"
    running = {}
    current = None
    failed = set()
    try:
        while True:
            try:
                raw = _settings(folder)
                wanted = set()
                if raw:
                    if raw != current:
                        config = _configure(folder, raw)
                    wanted = {DIRECTORY} | {p for p, wid in routes._read(state).items() if wid}
                failed.discard("config")
            except (OSError, ValueError, KeyError, TypeError):
                if "config" not in failed:
                    LOG.warning("LAN app configuration unavailable. Closing LAN listeners.")
                    failed.add("config")
                raw, wanted = None, set()
            for port in list(running):
                if raw != current or port not in wanted:
                    await running[port].cleanup()
                    del running[port]
            current = raw
            if not current:
                config = None
            for port in sorted(wanted - running.keys()):
                try:
                    running[port] = await _listen(*config, port, dispatch)
                    failed.discard(port)
                except OSError:
                    if port not in failed:
                        LOG.warning("LAN app port %s unavailable. Retrying.", port)
                        failed.add(port)
            await asyncio.sleep(POLL)
    finally:
        await asyncio.gather(*(runner.cleanup() for runner in running.values()))
