"""``python app.py`` must serve the application with the settings of its environment."""
import sys

import pytest
import uvicorn

from src import app_cli


@pytest.mark.parametrize(("environment", "address", "seconds_to_finish"), [
    ({}, ("127.0.0.1", 7011), 900),
    (
        {"APP_BIND": "0.0.0.0", "APP_PORT": "8123", "ODYSSEUS_GRACEFUL_SHUTDOWN_TIMEOUT": "30"},
        ("0.0.0.0", 8123),
        30,
    ),
])
def test_serves_the_application(monkeypatch, environment, address, seconds_to_finish):
    import app as application

    for name in ("APP_BIND", "APP_PORT", "ODYSSEUS_GRACEFUL_SHUTDOWN_TIMEOUT"):
        monkeypatch.delenv(name, raising=False)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(sys, "path", sys.path.copy())
    # The real one replaces the logging of the whole test process.
    monkeypatch.setattr(uvicorn.Config, "configure_logging", lambda _config: None)
    served = []
    monkeypatch.setattr(uvicorn.Server, "run", lambda server: served.append(server.config))

    app_cli.main()

    [config] = served
    assert config.app is application.app
    assert (config.host, config.port) == address
    assert config.timeout_graceful_shutdown == seconds_to_finish
