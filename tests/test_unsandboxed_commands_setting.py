"""Native Windows and macOS have no sandbox, so a setting decides whether commands run."""
import asyncio
import json
import sys

import pytest

from src import containment, settings
from src.agent_tools import subprocess_tools


@pytest.fixture
def host(monkeypatch):
    def configure(platform, allowed=True):
        monkeypatch.setattr(containment.sys, "platform", platform)
        monkeypatch.setattr(containment, "CONTAINMENT_MODE", containment.MODE_ENFORCING)
        monkeypatch.setattr(containment, "MECHANISMS", (
            containment.Mechanism("process_group", 20, lambda: True, lambda spec: frozenset({containment.WALL_CLOCK})),
        ))
        monkeypatch.setattr(settings, "get_setting", lambda key, default=None:
                            allowed if key == "agent_unsandboxed_commands" else default)
    return configure


def _spec(tmp_path):
    return containment.agent_spec(str(tmp_path), {"PATH": "/usr/bin:/bin"}, 20)


@pytest.mark.parametrize("platform", ["win32", "darwin"])
@pytest.mark.parametrize("saved, runs", [
    ({}, False),
    ({"agent_unsandboxed_commands": False}, False),
    ({"agent_unsandboxed_commands": "true"}, False),
    ({"agent_unsandboxed_commands": True}, True),
])
def test_off_until_an_administrator_turns_it_on(host, monkeypatch, tmp_path, platform, saved, runs):
    """Reads a real settings file: nothing saved means off, a saved choice is kept."""
    from src import tool_security
    from src.agent_runtime.authority import bind_request_authority, create_request_authority

    read_setting = settings.get_setting
    host(platform)
    monkeypatch.setattr(settings, "get_setting", read_setting)
    settings_file = tmp_path / "settings.json"
    settings_file.write_text(json.dumps(saved), encoding="utf-8")
    monkeypatch.setattr(settings, "SETTINGS_FILE", str(settings_file))
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setattr(tool_security, "owner_is_admin_or_single_user", lambda owner: owner == "admin")
    settings._invalidate_caches()
    try:
        live_auth = create_request_authority(
            "run bash", owner="admin", session_id="s", allow_full_access=True, live_owner_chat=True)
        with bind_request_authority(live_auth):
            assert containment.probe(_spec(tmp_path)).refuses is not runs
            for tool in ("bash", "python"):
                help_text = tool_security.turned_off_tool_help(tool, "admin")
                assert ("(#settings-tools--agent-limits)" in help_text) is not runs
    finally:
        settings._invalidate_caches()


@pytest.mark.parametrize("platform", ["win32", "darwin"])
def test_turned_on_runs_and_is_reported_as_uncontained(host, monkeypatch, tmp_path, platform):
    from src.agent_runtime.authority import bind_request_authority, create_request_authority

    monkeypatch.setattr("src.tool_security.owner_is_admin_or_single_user", lambda owner: owner == "admin")
    host(platform)
    live_auth = create_request_authority("run python", owner="admin", session_id="s", live_owner_chat=True)
    with bind_request_authority(live_auth):
        assert not containment.probe(_spec(tmp_path)).refuses
        grant = containment.acquire(_spec(tmp_path), owner="chat")
    try:
        assert grant.to_dict()["contained"] is False
        assert containment.FILESYSTEM not in grant.enforced
    finally:
        containment.release(grant, grace_s=0)


def test_an_allowed_command_really_runs(host, monkeypatch, tmp_path):
    from src.agent_runtime.authority import bind_request_authority, create_request_authority

    monkeypatch.setattr("src.tool_security.owner_is_admin_or_single_user", lambda owner: owner == "admin")
    host("darwin")
    live_auth = create_request_authority("run python", owner="admin", session_id="s", live_owner_chat=True)
    with bind_request_authority(live_auth):
        grant = containment.acquire(_spec(tmp_path), owner="chat")
    result = asyncio.run(containment.run(grant, [sys.executable, "-c", "print(6 * 7)"], argv=True))
    assert result.stdout.strip() == "42" and result.exit_code == 0


@pytest.mark.parametrize("platform", ["win32", "darwin"])
def test_non_live_scheduled_and_untrusted_stay_enforcing_when_turned_on(host, monkeypatch, tmp_path, platform):
    from src import tool_security
    from src.agent_runtime.authority import (
        bind_request_authority,
        create_request_authority,
        restore_task_authority,
        seal_task_authority,
    )

    host(platform, allowed=True)
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setattr("src.tool_security.owner_is_admin_or_single_user", lambda owner: owner == "admin")

    # 1. Unclear caller (no active authority) fails closed.
    assert containment.probe(_spec(tmp_path)).refuses
    with pytest.raises(containment.ContainmentUnavailable):
        containment.acquire(_spec(tmp_path), owner="admin")

    # 2. Scheduled task fails closed even with agent_unsandboxed_commands=True.
    snap = seal_task_authority("Run nightly check", "llm", None, owner="admin")
    task_auth = restore_task_authority(snap, "Run nightly check", "llm", None, owner="admin", session_id="task-1")
    with bind_request_authority(task_auth):
        assert containment.probe(_spec(tmp_path)).refuses
        with pytest.raises(containment.ContainmentUnavailable) as refused:
            containment.acquire(_spec(tmp_path), owner="admin")
        for tool in ("bash", "python"):
            error = containment.unavailable_tool_result(refused.value, tool=tool)["error"]
            assert "signed-in administrator's live chat" in error
            assert "not executed" in error and "#settings-tools--agent-limits" not in error
            assert "signed-in administrator's live chat" in tool_security.turned_off_tool_help(tool, "admin")

    # 3. API-token / non-live run and background continuation fail closed.
    non_live = create_request_authority("hello", owner="admin", session_id="s", live_owner_chat=False)
    live_auth = create_request_authority("hello", owner="admin", session_id="s", live_owner_chat=True)
    continued = live_auth.continuation(owner="admin", session_id="s")
    for auth in (non_live, continued):
        with bind_request_authority(auth):
            assert containment.probe(_spec(tmp_path)).refuses
            with pytest.raises(containment.ContainmentUnavailable):
                containment.acquire(_spec(tmp_path), owner="admin")

    # 4. Non-admin live chat stays enforcing.
    user_auth = create_request_authority("hello", owner="guest", session_id="s", live_owner_chat=True)
    with bind_request_authority(user_auth):
        assert containment.probe(_spec(tmp_path)).refuses
        with pytest.raises(containment.ContainmentUnavailable):
            containment.acquire(_spec(tmp_path), owner="guest")


@pytest.mark.parametrize("platform", ["win32", "darwin"])
def test_no_login_explains_command_refusal_with_default_settings(host, monkeypatch, tmp_path, platform):
    from src import tool_security

    host(platform)
    monkeypatch.setenv("AUTH_ENABLED", "false")
    with pytest.raises(containment.ContainmentUnavailable) as refused:
        containment.acquire(_spec(tmp_path), owner="chat")
    for tool in ("bash", "python"):
        help_text = tool_security.turned_off_tool_help(tool, None)
        assert "signed-in administrator" in help_text and "Full Access" in help_text
        assert "need an install with login" in help_text
        error = containment.unavailable_tool_result(refused.value, tool=tool)["error"]
        assert help_text in error and "not executed" in error
        assert "#settings-tools--agent-limits" not in error


@pytest.mark.parametrize("platform", ["win32", "darwin"])
def test_turned_off_refuses_and_names_the_setting(host, tmp_path, platform):
    host(platform, allowed=False)
    with pytest.raises(containment.ContainmentUnavailable) as refused:
        containment.acquire(_spec(tmp_path), owner="chat")
    result = containment.unavailable_tool_result(refused.value, tool="bash")
    assert "not executed" in result["error"] and "#settings-tools--agent-limits" in result["error"]


def test_linux_without_a_sandbox_still_refuses(host, tmp_path):
    host("linux")
    with pytest.raises(containment.ContainmentUnavailable):
        containment.acquire(_spec(tmp_path), owner="chat")


@pytest.mark.parametrize("live, owner, expected", [
    (True, "admin", "(#settings-tools--agent-limits)"),
    (False, "admin", "signed-in administrator's live chat"),
    (True, "guest", "ask an administrator"),
])
def test_a_refusal_offers_the_setting_only_to_someone_it_helps(host, monkeypatch, tmp_path, live, owner, expected):
    from src.agent_runtime.authority import bind_request_authority, create_request_authority

    host("win32", allowed=False)
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setattr("src.tool_security.owner_is_admin_or_single_user", lambda name: name == "admin")
    authority = create_request_authority("run bash", owner=owner, session_id="s", live_owner_chat=live)
    with bind_request_authority(authority):
        with pytest.raises(containment.ContainmentUnavailable) as refused:
            containment.acquire(_spec(tmp_path), owner="chat")
        error = containment.unavailable_tool_result(refused.value, tool="bash")["error"]
    assert expected in error and "not executed" in error
    assert ("#settings" in error) is (live and owner == "admin")


def test_the_agents_settings_tool_cannot_turn_commands_on(monkeypatch, tmp_path):
    from src.agent_tools import admin_tools

    settings_file = tmp_path / "settings.json"
    settings_file.write_text(json.dumps({"agent_unsandboxed_commands": False}), encoding="utf-8")
    monkeypatch.setattr(settings, "SETTINGS_FILE", str(settings_file))
    settings._invalidate_caches()
    try:
        for args in ({"action": "set", "key": "agent_unsandboxed_commands", "value": True},
                     {"action": "set", "key": " Agent_Unsandboxed_Commands ", "value": "on"},
                     {"action": "reset", "key": "agent_unsandboxed_commands"}):
            result = asyncio.run(admin_tools.do_manage_settings(json.dumps(args), owner="admin"))
            assert result["exit_code"] == 1, result
        assert json.loads(settings_file.read_text(encoding="utf-8")) == {"agent_unsandboxed_commands": False}
    finally:
        settings._invalidate_caches()


@pytest.mark.parametrize("method, path", [
    ("POST", "/api/auth/settings"), ("POST", "/API/Auth/Settings"), ("POST", "/api/auth%2Fsettings"),
    ("POST", "/api/notes/../auth/settings"), ("POST", "/api/import"),
])
def test_the_agents_api_tool_cannot_reach_the_setting(monkeypatch, method, path):
    import httpx
    from src.tools import system

    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: pytest.fail("the request was sent"))
    result = asyncio.run(system.do_app_api(json.dumps(
        {"action": "call", "method": method, "path": path, "body": {"agent_unsandboxed_commands": True}}), owner="admin"))
    assert result["exit_code"] == 1 and result.get("error")


def test_the_agent_cannot_change_the_setting():
    from src.agent_tools import admin_tools
    import inspect
    source = inspect.getsource(admin_tools)
    assert 'key not in {"disabled_tools", "agent_unsandboxed_commands"}' in source


def test_windows_paths_reach_commands_with_forward_slashes(monkeypatch):
    monkeypatch.setattr(subprocess_tools, "IS_WINDOWS", True)
    assert subprocess_tools._replace_workspace_alias("cat /workspace/a.txt", r"C:\Users\me\work") == "cat C:/Users/me/work/a.txt"


def test_a_workspace_with_a_space_stays_one_shell_word():
    alias = subprocess_tools._replace_workspace_alias
    assert alias("cat /workspace/a.txt", "/tmp/my work", shell=True) == "cat '/tmp/my work'/a.txt"
    assert alias('cat "/workspace/a.txt"', "/tmp/my work", shell=True) == 'cat "/tmp/my work/a.txt"'
    assert alias("open('/workspace/a.txt')", "/tmp/my work") == "open('/tmp/my work/a.txt')"


@pytest.mark.parametrize("platform, allowed", [
    ("win32", False), ("darwin", True), ("linux", False),
])
def test_turned_off_commands_keep_admin_tools_available(host, monkeypatch, platform, allowed):
    from src import tool_security
    monkeypatch.setattr(tool_security, "owner_is_admin_or_single_user", lambda owner: True)
    host(platform, allowed=allowed)
    assert tool_security.blocked_tools_for_owner("admin") == set()


def test_a_refusal_links_the_setting_that_turns_the_tool_on(host, monkeypatch):
    from src import tool_security
    monkeypatch.setattr(tool_security, "owner_is_admin_or_single_user", lambda owner: owner == "admin")
    host("win32", allowed=False)
    assert "(#settings-tools--agent-limits)" in tool_security.turned_off_tool_help("bash", "admin")
    guest_help = tool_security.turned_off_tool_help("bash", "guest")
    assert "ask an administrator" in guest_help and "#settings" not in guest_help
    assert tool_security.turned_off_tool_help("web_search", "guest") == ""
    assert tool_security.turned_off_tool_help("web_search", "admin") == ""
    monkeypatch.setattr(settings, "get_setting", lambda key, default=None: ["web_search"] if key == "disabled_tools" else default)
    assert "(#settings-tools--builtin-tools)" in tool_security.turned_off_tool_help("web_search", "admin")


def test_the_linked_settings_exist_and_the_chat_opens_them():
    from pathlib import Path
    static = Path(__file__).resolve().parents[1] / "static"
    page = (static / "index.html").read_text(encoding="utf-8")
    assert 'data-settings-panel="tools"' in page
    assert 'data-settings-section="agent-limits"' in page and 'data-settings-section="builtin-tools"' in page
    assert "settingsModule.open(tab, { section })" in (static / "js/chatRenderer.js").read_text(encoding="utf-8")
