import socket

import pytest

from core import platform_compat

V6 = (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", 8000, 0, 0))
V4 = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 8000))


@pytest.fixture
def lookup(monkeypatch):
    def fake(host, *args, **kwargs):
        return [V6, V4]

    monkeypatch.setattr(socket, "getaddrinfo", fake)
    return fake


@pytest.mark.parametrize("host", ["localhost", "LOCALHOST", b"localhost"])
def test_windows_tries_ipv4_localhost_first_and_keeps_ipv6(monkeypatch, lookup, host):
    monkeypatch.setattr(platform_compat, "IS_WINDOWS", True)
    platform_compat.prefer_ipv4_localhost()
    assert socket.getaddrinfo(host, 8000) == [V4, V6]


@pytest.mark.parametrize("host", ["example.com", None])
def test_other_names_keep_their_order(monkeypatch, lookup, host):
    monkeypatch.setattr(platform_compat, "IS_WINDOWS", True)
    platform_compat.prefer_ipv4_localhost()
    assert socket.getaddrinfo(host, 8000) == [V6, V4]


def test_applied_once(monkeypatch, lookup):
    monkeypatch.setattr(platform_compat, "IS_WINDOWS", True)
    platform_compat.prefer_ipv4_localhost()
    first = socket.getaddrinfo
    platform_compat.prefer_ipv4_localhost()
    assert socket.getaddrinfo is first


def test_other_systems_are_untouched(monkeypatch, lookup):
    monkeypatch.setattr(platform_compat, "IS_WINDOWS", False)
    platform_compat.prefer_ipv4_localhost()
    assert socket.getaddrinfo is lookup
