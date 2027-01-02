"""Two separate WhatsApp users on the fake bridge. No real account is ever used."""
import sys
import time
from pathlib import Path

import pytest

from src import constants, settings
from src.whatsapp import bridge
from src.whatsapp import service as service_module

FAKE_BRIDGE = Path(__file__).with_name("fake_whatsapp_bridge.py")
ACCOUNTS = {
    "alice": ("15550100001", "Ann Example", "15550100002"),
    "bob": ("15550100003", "Ben Example", "15550100004"),
}


def wait_until(condition, seconds=15):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if condition():
            return
        time.sleep(0.02)
    raise AssertionError("WhatsApp did not reach the expected state")


def connect(service, owner):
    """Connect the account of ``owner`` and wait for its first messages."""
    account = service.account(owner)
    bridge.node_command = lambda: [sys.executable, str(FAKE_BRIDGE), *ACCOUNTS[owner]]
    account.connect()
    wait_until(lambda: account.status()["state"] == "connected"
               and len(account.store.search("Private words")) == 1
               and any(row["media"] for row in account.store.messages(1)))
    return account


@pytest.fixture
def whatsapp(tmp_path, monkeypatch):
    """The feature switched on, with its data in a scratch directory."""
    monkeypatch.setattr(constants, "WHATSAPP_DIR", str(tmp_path / "whatsapp"))
    monkeypatch.setattr(settings, "FEATURES_FILE", str(tmp_path / "features.json"))
    monkeypatch.setattr(bridge, "node_command", bridge.node_command)
    bridge._node_version.cache_clear()
    monkeypatch.setenv("AUTH_ENABLED", "true")
    settings.save_features({**settings.DEFAULT_FEATURES, "whatsapp": True})
    yield service_module.service
    service_module.service.stop_all()
    settings._invalidate_caches()
