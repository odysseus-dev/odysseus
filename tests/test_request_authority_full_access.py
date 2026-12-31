"""Tests for Harness V2 safeguards defaults, saved-choice persistence, and error links."""
import json
from unittest.mock import AsyncMock

import pytest

from src.agent_runtime.authority import (
    ExactOperation,
    create_request_authority,
    restore_task_authority,
    seal_task_authority,
)
from src.settings import DEFAULT_SETTINGS
from src.tool_capabilities import ToolRunSecurityContext
from src.tool_policy import ToolPolicy
from src.tool_types import ToolBlock


MESSAGE = "can u find me where to get lesson and where job interviews"


def _permits_search(monkeypatch, *, setting, trusted=True):
    monkeypatch.setattr("src.settings.load_settings", lambda: {"preview_full_access": setting})
    monkeypatch.setattr("src.tool_security.owner_is_admin_or_single_user", lambda owner: trusted)
    authority = create_request_authority(MESSAGE, owner="admin", session_id="s")
    operation = ExactOperation.normalize("web_search", json.dumps({"query": "ai mock interview"}))
    return authority.permits(operation)


def test_safeguard_defaults_ship_off():
    assert DEFAULT_SETTINGS["preview_full_access"] is True
    assert DEFAULT_SETTINGS["external_untrusted_context_gate"] is False
    assert DEFAULT_SETTINGS["agent_unsandboxed_commands"] is True
    assert DEFAULT_SETTINGS["followup_suggestions"] is True


def test_saved_safeguard_choices_are_preserved(tmp_path, monkeypatch):
    import src.settings as settings_mod

    settings_file = tmp_path / "settings.json"
    settings_file.write_text(
        json.dumps(
            {
                "preview_full_access": False,
                "external_untrusted_context_gate": True,
                "agent_unsandboxed_commands": False,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(settings_mod, "SETTINGS_FILE", str(settings_file))
    settings_mod._invalidate_caches()
    try:
        loaded = settings_mod.load_settings()
        assert loaded["preview_full_access"] is False
        assert loaded["external_untrusted_context_gate"] is True
        assert loaded["agent_unsandboxed_commands"] is False
    finally:
        settings_mod._invalidate_caches()


def test_full_access_owner_may_call_web_search(monkeypatch):
    assert _permits_search(monkeypatch, setting=True)


def test_full_access_off_keeps_the_narrow_grant(monkeypatch):
    assert not _permits_search(monkeypatch, setting=False)


def test_untrusted_owner_never_gets_full_access(monkeypatch):
    assert not _permits_search(monkeypatch, setting=True, trusted=False)


def test_full_access_still_respects_disabled_tools_policy(monkeypatch):
    monkeypatch.setattr("src.settings.load_settings", lambda: {"preview_full_access": True})
    monkeypatch.setattr("src.tool_security.owner_is_admin_or_single_user", lambda owner: True)
    grant = create_request_authority(
        MESSAGE,
        owner="admin",
        session_id="s",
        policy=ToolPolicy(disabled_tools=frozenset({"web_search"})),
    )
    assert not grant.permits(ExactOperation.normalize("web_search", '{"query":"x"}'))


def test_scheduled_tasks_never_get_full_access_or_bypass_approval(monkeypatch):
    monkeypatch.setattr("src.settings.load_settings", lambda: {"preview_full_access": True})
    monkeypatch.setattr("src.tool_security.owner_is_admin_or_single_user", lambda owner: True)
    # Upgrade task with no stored authority stays waiting for approval (empty grants).
    unapproved = restore_task_authority(None, "Run bash in workspace", "llm", None, owner="admin")
    assert unapproved.grants == ()
    assert not unapproved.permits(ExactOperation.normalize("bash", "pwd"))

    # Sealed task stays scoped to its prompt rather than gaining full access.
    snap = seal_task_authority("List my tasks", "llm", None, owner="admin")
    restored = restore_task_authority(snap, "List my tasks", "llm", None, owner="admin", session_id="run")
    assert restored.permits(ExactOperation.normalize("manage_tasks", '{"action":"list"}'))
    assert not restored.permits(ExactOperation.normalize("bash", "pwd"))


def test_admin_authority_keeps_open_calendar_arguments_when_full_access_on(monkeypatch):
    monkeypatch.setattr("src.settings.load_settings", lambda: {"preview_full_access": True})
    monkeypatch.setattr("src.tool_security.owner_is_admin_or_single_user", lambda owner: True)
    grant = create_request_authority("list my calendar events this week", owner="alice")
    assert grant.permits(
        ExactOperation.normalize(
            "manage_calendar",
            '{"action":"list_events","start":"2026-12-07T00:00:00","end":"2026-12-13T23:59:59"}',
        )
    )
    assert grant.permits(
        ExactOperation.normalize(
            "manage_calendar",
            '{"action":"list_events","start":"2027-01-01T00:00:00"}',
        )
    )


def test_non_admin_authority_still_binds_inferred_read_arguments(monkeypatch):
    monkeypatch.setattr("src.settings.load_settings", lambda: {"preview_full_access": True})
    monkeypatch.setattr("src.tool_security.owner_is_admin_or_single_user", lambda owner: False)
    grant = create_request_authority("list my calendar events this week", owner="alice")
    assert not grant.permits(
        ExactOperation.normalize(
            "manage_calendar",
            '{"action":"list_events","start":"2027-01-01T00:00:00"}',
        )
    )


def test_search_and_ls_sibling_additions_and_active_document(monkeypatch):
    monkeypatch.setattr("src.settings.load_settings", lambda: {"preview_full_access": False})
    monkeypatch.setattr("src.tool_security.owner_is_admin_or_single_user", lambda owner: False)

    search_grant = create_request_authority(
        "Search the web for consumer EEG headset prices under $500 and cite sources"
    )
    assert search_grant.permits(ExactOperation.normalize("web_search", '{"query":"eeg"}'))
    assert search_grant.permits(ExactOperation.normalize("web_fetch", '{"url":"https://example.com"}'))

    ls_grant = create_request_authority("run ls", execution_allowed=True)
    assert ls_grant.permits(ExactOperation.normalize("ls", "{}"))
    assert ls_grant.permits(ExactOperation.normalize("bash", '{"command":"ls -la"}'))

    doc_grant = create_request_authority("try again", active_document=True)
    for tool in ("edit_document", "update_document", "suggest_document"):
        assert doc_grant.permits(ExactOperation.normalize(tool, "{}"))


@pytest.mark.asyncio
async def test_blocked_actions_name_cause_and_link_to_setting(monkeypatch):
    from src import tool_execution as execution

    monkeypatch.setattr("src.tool_security.owner_is_admin_or_single_user", lambda owner: True)
    monkeypatch.setattr(execution, "_execute_tool_block_impl", AsyncMock())

    # 1. Full Access turned off -> error names Full Access and links to Agent settings.
    monkeypatch.setattr(
        "src.settings.load_settings",
        lambda: {"preview_full_access": False, "disabled_tools": []},
    )
    monkeypatch.setattr(
        "src.settings.get_setting",
        lambda key, default=None: [] if key == "disabled_tools" else default,
    )
    narrow = create_request_authority("Transcribe /workspace/input/audio.wav", owner="admin", session_id="s")
    _, res_full = await execution.execute_tool_block(
        ToolBlock("web_search", '{"query":"test"}'),
        owner="admin",
        session_id="s",
        security_context=execution.NO_TOOL_SECURITY_CONTEXT,
        request_authority=narrow,
    )
    assert res_full["blocked"] is True
    assert "Full Access" in res_full["error"]
    assert "#settings-tools--agent-limits" in res_full["error"]

    # 2. Tool turned off in disabled_tools -> error names Built-in Tools setting link.
    monkeypatch.setattr(
        "src.settings.get_setting",
        lambda key, default=None: ["web_search"] if key == "disabled_tools" else default,
    )
    _, res_disabled = await execution.execute_tool_block(
        ToolBlock("web_search", '{"query":"test"}'),
        owner="admin",
        session_id="s",
        disabled_tools={"web_search"},
        security_context=execution.NO_TOOL_SECURITY_CONTEXT,
        request_authority=narrow,
    )
    assert res_disabled["blocked"] is True
    assert "#settings-tools--builtin-tools" in res_disabled["error"]

    # 3. Prompt-injection guard turned on -> decision names guard and links to Agent settings.
    monkeypatch.setattr(
        "src.settings.get_setting",
        lambda key, default=None: True if key == "external_untrusted_context_gate" else default,
    )
    sec = ToolRunSecurityContext(external_untrusted_context_seen=True, external_sources=["web_fetch"])
    decision = sec.decision_for("bash", "echo hi")
    assert decision.allowed is False
    assert "Prompt-injection guard" in decision.reason
    assert "#settings-tools--agent-limits" in decision.reason


@pytest.mark.asyncio
async def test_manage_settings_cannot_modify_safeguard_switches(monkeypatch):
    from src.agent_tools.admin_tools import do_manage_settings

    monkeypatch.setattr("src.tool_security.owner_is_admin_or_single_user", lambda owner: True)
    saved = {}
    monkeypatch.setattr("src.settings.save_settings", lambda data: saved.update(data))

    for key, val in (("preview_full_access", True), ("external_untrusted_context_gate", False)):
        res = await do_manage_settings(json.dumps({"action": "set", "key": key, "value": val}), owner="admin")
        assert "error" in res
        assert not saved


def test_unsandboxed_commands_setting_controls_non_linux_only(tmp_path, monkeypatch):
    from src import containment

    monkeypatch.setattr(containment, "_select", lambda spec: (None, frozenset()))
    monkeypatch.setattr(containment, "_write_record", lambda grant: None)
    spec = containment.ContainmentSpec(
        workspace=str(tmp_path),
        env={},
        wall_clock_s=10,
        required=frozenset({containment.FILESYSTEM, containment.PROCESS_TREE}),
    )

    # On macOS/Windows with agent_unsandboxed_commands=True, commands run report-only.
    monkeypatch.setattr(containment.sys, "platform", "darwin")
    monkeypatch.setattr("src.settings.get_setting", lambda key, default=None: True if key == "agent_unsandboxed_commands" else default)
    grant = containment.acquire(spec, owner="admin")
    assert grant.mode == containment.MODE_REPORT_ONLY

    # On macOS/Windows with agent_unsandboxed_commands=False, commands are refused with a setting link.
    monkeypatch.setattr("src.settings.get_setting", lambda key, default=None: False if key == "agent_unsandboxed_commands" else default)
    with pytest.raises(containment.ContainmentUnavailable) as exc_info:
        containment.acquire(spec, owner="admin")
    err = containment.unavailable_tool_result(exc_info.value, tool="bash")["error"]
    assert "#settings-tools--agent-limits" in err

    # On Linux, agent_unsandboxed_commands=True is ignored and enforcement stays strict.
    monkeypatch.setattr(containment.sys, "platform", "linux")
    monkeypatch.setattr("src.settings.get_setting", lambda key, default=None: True if key == "agent_unsandboxed_commands" else default)
    with pytest.raises(containment.ContainmentUnavailable):
        containment.acquire(spec, owner="admin")
