"""Let tests that fake HTTP by patching `httpx.<method>` keep doing so.

Production `src.url_safety.safe_httpx_request` always sends through its pinned
transport, so a patched `httpx.get` is never called and the request would go to
the network. Tests about provider URLs and response handling, not about
pinning, opt in here: the request still passes URL syntax and literal-IP
validation, then reaches the patched method. Unpatched methods use the real
function, so the pinning tests in `test_outbound_url_and_ssrf_boundaries.py`
must not use this helper.
"""

from __future__ import annotations

import httpx

_METHODS = ("get", "post", "put", "delete", "head", "patch", "request")
_ORIGINALS = {name: getattr(httpx, name) for name in _METHODS}


def route_safe_requests_to_patched_httpx(monkeypatch) -> None:
    from src import url_safety

    real = url_safety.safe_httpx_request

    def dispatch(method, url, *, block_private=False, verify=True, follow_redirects=False,
                 httpx_module=None, **kwargs):
        cleaned = url_safety._validate_url_syntax_and_literal_ip(url, block_private=block_private)
        name = str(method or "get").strip().lower()
        target = getattr(httpx_module or httpx, name, None)
        if target is None or target is _ORIGINALS.get(name):
            return real(method, url, block_private=block_private, verify=verify,
                        follow_redirects=follow_redirects, httpx_module=httpx_module, **kwargs)
        call_kwargs = dict(kwargs)
        if verify is not True:
            call_kwargs.setdefault("verify", verify)
        try:
            return target(cleaned, follow_redirects=follow_redirects, **call_kwargs)
        except TypeError:
            return target(cleaned, **call_kwargs)

    monkeypatch.setattr(url_safety, "safe_httpx_request", dispatch)
