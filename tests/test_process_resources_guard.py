"""Regression tests for Harness V2 launch workspace guard settings gating."""
import pytest

from src import constants
from src.agent_runtime.process_resources import guard_launch_workspace
from src.agent_runtime.resources import FilesystemRoot, ResourceIdentityError


def _control_state_root(tmp_path, monkeypatch, *, owner="alice"):
    workspace = tmp_path / "home"
    workspace.mkdir()
    (workspace / "app.db").write_text("x", encoding="utf-8")
    monkeypatch.setattr(constants, "APP_DB", str(workspace / "app.db"))
    return FilesystemRoot.seal(str(workspace), owner=owner)


def test_guard_launch_workspace_rejects_admin_when_unsandboxed_commands_off(tmp_path, monkeypatch):
    root = _control_state_root(tmp_path, monkeypatch)
    monkeypatch.setattr("src.tool_security.owner_is_admin_or_single_user", lambda owner: True)
    monkeypatch.setattr(
        "src.settings.load_settings",
        lambda: {"preview_full_access": True, "agent_unsandboxed_commands": False},
    )
    monkeypatch.setattr(
        "src.settings.get_setting",
        lambda key, default=None: False if key == "agent_unsandboxed_commands" else default,
    )
    with pytest.raises(ResourceIdentityError):
        guard_launch_workspace(root, owner="alice")


def test_guard_launch_workspace_rejects_admin_when_full_access_off(tmp_path, monkeypatch):
    root = _control_state_root(tmp_path, monkeypatch)
    monkeypatch.setattr("src.tool_security.owner_is_admin_or_single_user", lambda owner: True)
    monkeypatch.setattr(
        "src.settings.load_settings",
        lambda: {"preview_full_access": False, "agent_unsandboxed_commands": True},
    )
    monkeypatch.setattr(
        "src.settings.get_setting",
        lambda key, default=None: True if key == "agent_unsandboxed_commands" else default,
    )
    with pytest.raises(ResourceIdentityError):
        guard_launch_workspace(root, owner="alice")


def test_guard_launch_workspace_rejects_non_admin_even_when_settings_enabled(tmp_path, monkeypatch):
    root = _control_state_root(tmp_path, monkeypatch)
    monkeypatch.setattr("src.tool_security.owner_is_admin_or_single_user", lambda owner: False)
    monkeypatch.setattr(
        "src.settings.load_settings",
        lambda: {"preview_full_access": True, "agent_unsandboxed_commands": True},
    )
    monkeypatch.setattr(
        "src.settings.get_setting",
        lambda key, default=None: True if key == "agent_unsandboxed_commands" else default,
    )
    with pytest.raises(ResourceIdentityError):
        guard_launch_workspace(root, owner="bob")


def test_guard_launch_workspace_allows_trusted_admin_when_both_settings_on(tmp_path, monkeypatch):
    root = _control_state_root(tmp_path, monkeypatch)
    monkeypatch.setattr("src.tool_security.owner_is_admin_or_single_user", lambda owner: True)
    monkeypatch.setattr(
        "src.settings.load_settings",
        lambda: {"preview_full_access": True, "agent_unsandboxed_commands": True},
    )
    monkeypatch.setattr(
        "src.settings.get_setting",
        lambda key, default=None: True if key == "agent_unsandboxed_commands" else default,
    )
    guard_launch_workspace(root, owner="alice")
