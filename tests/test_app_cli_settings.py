import pytest

from src.app_cli import server_settings


def _settings(monkeypatch, **env):
    for key in ("APP_BIND", "APP_PORT", "ODYSSEUS_GRACEFUL_SHUTDOWN_TIMEOUT"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return server_settings()


def test_defaults(monkeypatch):
    assert _settings(monkeypatch) == ("127.0.0.1", 7011, 900)


def test_blank_bind_and_port_fall_back_to_loopback_defaults(monkeypatch):
    # An empty APP_BIND must not reach uvicorn: "" binds every interface.
    assert _settings(monkeypatch, APP_BIND="", APP_PORT=" ") == ("127.0.0.1", 7011, 900)


def test_explicit_values_are_stripped(monkeypatch):
    assert _settings(
        monkeypatch, APP_BIND=" 0.0.0.0 ", APP_PORT=" 7860 ",
        ODYSSEUS_GRACEFUL_SHUTDOWN_TIMEOUT=" 30 ",
    ) == ("0.0.0.0", 7860, 30)


@pytest.mark.parametrize("port", ["abc", "0", "65536", "-1"])
def test_invalid_port_names_the_variable(monkeypatch, port):
    with pytest.raises(ValueError, match="APP_PORT"):
        _settings(monkeypatch, APP_PORT=port)
