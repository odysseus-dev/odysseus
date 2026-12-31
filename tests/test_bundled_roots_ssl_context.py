"""Ordinary websites must verify on computers whose own certificate list is incomplete."""
import ssl

import certifi

from src import tls_overrides


def _roots(ctx):
    return set(ctx.get_ca_certs(binary_form=True))


def _bundled():
    return _roots(ssl.create_default_context(cafile=certifi.where()))


def _empty_system(monkeypatch):
    monkeypatch.setattr(tls_overrides.ssl, "create_default_context", lambda: ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT))


def test_bundled_certificates_fill_the_gaps(monkeypatch):
    bundled = _bundled()
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    _empty_system(monkeypatch)
    ctx = tls_overrides.ssl_context_with_bundled_roots()
    assert _roots(ctx) == bundled
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname


def test_an_operators_own_list_is_not_widened(monkeypatch):
    monkeypatch.setenv("SSL_CERT_FILE", certifi.where())
    _empty_system(monkeypatch)
    assert not _roots(tls_overrides.ssl_context_with_bundled_roots())
