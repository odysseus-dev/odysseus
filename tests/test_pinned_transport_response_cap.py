"""Regression: pinned transports must not buffer an unbounded response body.

Both the integration api_call transport and the webhook delivery
transport joined every streamed chunk into memory. A hostile or
broken endpoint returning a multi-GB body (or streaming forever)
would OOM the whole app, even though api_call only displays the
first 12,000 characters and webhook delivery only reads the status
code. The transports now cap what they buffer.
"""
import ipaddress
import sys
import types
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

# Minimal stubs so the modules import without the heavy app chain,
# mirroring tests/test_integrations_api_call_truncation.py.
for mod_name in ("core", "core.atomic_io", "core.platform_compat"):
    if mod_name not in sys.modules:
        sys.modules[mod_name] = types.ModuleType(mod_name)
if not hasattr(sys.modules["core.atomic_io"], "atomic_write_json"):
    sys.modules["core.atomic_io"].atomic_write_json = lambda *a, **kw: None
if not hasattr(sys.modules["core.platform_compat"], "safe_chmod"):
    sys.modules["core.platform_compat"].safe_chmod = lambda *a, **kw: None
if "src.secret_storage" not in sys.modules:
    stub = types.ModuleType("src.secret_storage")
    stub.encrypt = lambda s: s
    stub.decrypt = lambda s: s
    stub.is_encrypted = lambda s: False
    sys.modules["src.secret_storage"] = stub
if "src.constants" not in sys.modules:
    stub_c = types.ModuleType("src.constants")
    stub_c.DATA_DIR = "/tmp"
    stub_c.INTEGRATIONS_FILE = "/tmp/integrations_test.json"
    stub_c.SETTINGS_FILE = "/tmp/settings_test.json"
    sys.modules["src.constants"] = stub_c
_db = sys.modules.get("src.database")
if _db is None or not hasattr(_db, "Webhook"):
    stub_db = types.ModuleType("src.database")
    stub_db.SessionLocal = MagicMock()
    stub_db.Webhook = MagicMock()
    sys.modules["src.database"] = stub_db

from src import integrations, webhook_manager  # noqa: E402


def _transport_with_body(module, chunks, status=200):
    async def gen():
        for chunk in chunks:
            yield chunk

    core_resp = MagicMock()
    core_resp.status = status
    core_resp.headers = [(b"content-type", b"text/plain"),
                         (b"content-length", str(sum(len(c) for c in chunks)).encode())]
    core_resp.extensions = {}
    core_resp.aiter_stream = lambda: gen()
    core_resp.aclose = AsyncMock()

    if module is integrations:
        transport = module._PinnedAsyncTransport(
            [ipaddress.ip_address("93.184.216.34")])
    else:
        transport = module._PinnedAsyncTransport(
            ipaddress.ip_address("93.184.216.34"))
    transport._pool = MagicMock()
    transport._pool.handle_async_request = AsyncMock(return_value=core_resp)
    return transport


@pytest.mark.asyncio
@pytest.mark.parametrize("module", [integrations, webhook_manager])
async def test_oversized_body_is_capped(module):
    chunk = b"x" * (1024 * 1024)
    transport = _transport_with_body(module, [chunk] * 20)
    resp = await transport.handle_async_request(
        httpx.Request("GET", "http://api.example.com/items"))
    assert resp.status_code == 200
    assert len(resp.content) == module._MAX_RESPONSE_BYTES
    assert resp.headers["content-length"] == str(module._MAX_RESPONSE_BYTES)


@pytest.mark.asyncio
@pytest.mark.parametrize("module", [integrations, webhook_manager])
async def test_small_body_is_unchanged(module):
    transport = _transport_with_body(module, [b"hello ", b"world"])
    resp = await transport.handle_async_request(
        httpx.Request("GET", "http://api.example.com/items"))
    assert resp.content == b"hello world"
