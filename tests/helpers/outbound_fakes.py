"""Let tests that fake HTTP by patching `httpx.<method>` keep doing so.

Production `src.url_safety.safe_httpx_request` always sends through its pinned
transport, so a patched `httpx.get` is never called and the request would go to
the network. Tests about provider URLs and response handling, not about
pinning, opt in here: the request still passes URL syntax and literal-IP
validation, then reaches the patched method. An unpatched method raises
instead of reaching the real transport. Pinning tests exercise the production
transport directly.
"""

from __future__ import annotations

import httpx

_METHODS = ("get", "post", "put", "delete", "head", "patch", "request")
_ORIGINALS = {name: getattr(httpx, name) for name in _METHODS}


def route_safe_requests_to_patched_httpx(monkeypatch) -> None:
    from src import url_safety

    def dispatch(method, url, *, block_private=False, private_hosts=None, verify=True,
                 follow_redirects=False, httpx_module=None, **kwargs):
        del private_hosts
        cleaned = url_safety.validate_outbound_url(url, block_private=block_private)
        name = str(method or "get").strip().lower()
        target = getattr(httpx_module or httpx, name, None)
        if target is None or target is _ORIGINALS.get(name):
            raise AssertionError(f"Missing HTTP test fake for {name.upper()}")
        call_kwargs = dict(kwargs)
        if verify is not True:
            call_kwargs.setdefault("verify", verify)
        try:
            return target(cleaned, follow_redirects=follow_redirects, **call_kwargs)
        except TypeError:
            return target(cleaned, **call_kwargs)

    monkeypatch.setattr(url_safety, "safe_httpx_request", dispatch)
