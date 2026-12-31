"""Find the model servers running on the machines saved in Cookbook."""

import asyncio
import json
import logging
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import HTTPException

from routes._validators import validate_remote_host, validate_ssh_port
from routes.cookbook_helpers import run_ssh_command_async

logger = logging.getLogger(__name__)

PROBE = Path(__file__).resolve().parents[2] / "scripts" / "running_models_probe.py"
REMOTE_PYTHON = 'PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH" python3 -'
PROBE_TIMEOUT = 15
CACHE_SECONDS = 20

_cache: dict = {"at": 0.0, "servers": None, "value": None}
_lock = asyncio.Lock()


async def _probe(host: str, ssh_port: str | None, windows: bool = False) -> dict:
    if host:
        code, out, _err = await run_ssh_command_async(
            host, ssh_port, "python -" if windows else REMOTE_PYTHON, timeout=PROBE_TIMEOUT, connect_timeout=5,
            strict_host_key_checking=False, stdin_data=PROBE.read_bytes(),
        )
    else:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-I", str(PROBE), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            out, _err = await asyncio.wait_for(proc.communicate(), PROBE_TIMEOUT)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise
        code = proc.returncode
    if code:
        raise OSError(f"probe exited with {code}")
    # A login banner can come before the JSON line.
    return json.loads(out.decode("utf-8", "replace").strip().splitlines()[-1])


async def _reachable(host: str, port: int) -> bool:
    try:
        _reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), 2)
    except (OSError, asyncio.TimeoutError):
        return False
    writer.close()
    return True


def _saved_endpoints() -> dict[tuple[str, int], str]:
    from core.database import ModelEndpoint, SessionLocal

    db = SessionLocal()
    try:
        saved = {}
        for endpoint_id, base_url in db.query(ModelEndpoint.id, ModelEndpoint.base_url).all():
            try:
                url = urlsplit(base_url or "")
                saved[((url.hostname or "").lower(), url.port or (443 if url.scheme == "https" else 80))] = str(endpoint_id)
            except ValueError:
                continue
        return saved
    finally:
        db.close()


async def _scan_server(server: dict) -> dict:
    host = str(server.get("host") or "").strip()
    found = {"key": host, "name": str(server.get("name") or host or "Local"), "ok": False, "models": []}
    try:
        host = validate_remote_host(host) or ""
        report = await _probe(host, validate_ssh_port(str(server.get("port") or "").strip() or None), server.get("platform") == "windows")
    except (HTTPException, OSError, ValueError, IndexError, asyncio.TimeoutError) as error:
        logger.info("Could not scan %s for running models: %s", found["name"], type(error).__name__)
        return found
    address = host.rsplit("@", 1)[-1] or "127.0.0.1"
    addresses = [a for a in report.get("addresses") or [] if isinstance(a, str)]
    names = {address.lower(), *addresses} | ({"localhost", "127.0.0.1"} if not host else set())

    async def row(model: dict) -> dict:
        port, bound = int(model["port"]), str(model.get("address") or "")
        loopback = bound.startswith("127.") or bound == "::1"
        target = address if bound in ("", "*", "0.0.0.0", "::") or (loopback and not host) else bound
        url = f"http://{f'[{target}]' if ':' in target else target}:{port}/v1"
        usable = model["state"] in ("ready", "locked") and not (loopback and host) and await _reachable(target, port)
        return {
            "port": port, "engine": str(model.get("engine") or ""), "state": str(model["state"]),
            "models": [str(name) for name in model.get("models") or []][:20],
            "url": url if usable else "", "private": bool(loopback and host), "hosts": sorted(names | {target.lower()}),
        }

    rows = await asyncio.gather(*(row(model) for model in report.get("models") or []))
    return {**found, "ok": True, "machine": [report.get("host"), sorted(addresses)], "models": list(rows)}


async def find_running_models(servers: list, refresh: bool = False) -> dict:
    """Scan this machine and `servers`; an unreachable server is reported, not an error."""
    targets = [s for s in servers if isinstance(s, dict)]
    if not any(not str(s.get("host") or "").strip() for s in targets):
        targets.insert(0, {"name": "Local", "host": ""})
    key = json.dumps([[s.get("name"), s.get("host"), s.get("port")] for s in targets])
    async with _lock:
        if refresh or _cache["servers"] != key or time.monotonic() - _cache["at"] > CACHE_SECONDS:
            scanned = await asyncio.gather(*(_scan_server(s) for s in targets))
            _cache.update(at=time.monotonic(), servers=key, value=scanned)
        scanned = _cache["value"]
    saved = await asyncio.to_thread(_saved_endpoints)
    result, seen = [], []
    for server in scanned:
        machine = server.get("machine")
        if machine and machine in seen:
            continue  # the same machine saved twice
        seen.append(machine)
        models = []
        for model in server["models"]:
            endpoint_id = next((saved[(h, model["port"])] for h in model["hosts"] if (h, model["port"]) in saved), "")
            models.append({**{k: v for k, v in model.items() if k != "hosts"}, "added": bool(endpoint_id), "endpoint_id": endpoint_id})
        result.append({"key": server["key"], "name": server["name"], "ok": server["ok"], "models": models})
    return {"servers": result}
