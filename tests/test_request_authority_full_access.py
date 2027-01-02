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
from tests.approval_security_helpers import security_admin  # noqa: F401


MESSAGE = "can u find me where to get lesson and where job interviews"


def _permits_search(monkeypatch, *, setting, trusted=True, allow_full_access=True):
    monkeypatch.setattr("src.settings.load_settings", lambda: {"preview_full_access": setting})
    monkeypatch.setattr("src.tool_security.owner_is_admin_or_single_user", lambda owner: trusted)
    authority = create_request_authority(
        MESSAGE,
        owner="admin",
        session_id="s",
        allow_full_access=allow_full_access,
    )
    operation = ExactOperation.normalize("web_search", json.dumps({"query": "ai mock interview"}))
    return authority.permits(operation)


def test_shipped_safeguard_defaults():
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
    assert _permits_search(monkeypatch, setting=True, allow_full_access=True)


def test_default_create_request_authority_withholds_full_access(monkeypatch):
    """Unattended/token/default calls must not get full access without explicit opt-in."""
    assert not _permits_search(monkeypatch, setting=True, allow_full_access=False)
    monkeypatch.setattr("src.settings.load_settings", lambda: {"preview_full_access": True})
    monkeypatch.setattr("src.tool_security.owner_is_admin_or_single_user", lambda owner: True)
    default_grant = create_request_authority(MESSAGE, owner="admin", session_id="s")
    assert not default_grant.permits(ExactOperation.normalize("web_search", '{"query":"x"}'))
    assert not default_grant.permits(ExactOperation.normalize("send_email", "{}"))
    assert not default_grant.permits(ExactOperation.normalize("manage_settings", "{}"))


def test_full_access_off_keeps_the_narrow_grant(monkeypatch):
    assert not _permits_search(monkeypatch, setting=False, allow_full_access=True)


@pytest.mark.parametrize("access, guard", [("false", None), (1, 0), (["true"], "")])
def test_malformed_saved_safeguards_fail_closed(tmp_path, monkeypatch, access, guard):
    from src import settings

    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"preview_full_access": access, "external_untrusted_context_gate": guard}))
    monkeypatch.setattr(settings, "SETTINGS_FILE", path)
    monkeypatch.setattr(settings, "_settings_cache", None)
    loaded = settings.load_settings()
    assert loaded["preview_full_access"] is False
    assert loaded["external_untrusted_context_gate"] is True


def test_untrusted_owner_never_gets_full_access(monkeypatch):
    assert not _permits_search(monkeypatch, setting=True, trusted=False, allow_full_access=True)


def test_no_login_operator_keeps_narrow_turn_authority(monkeypatch):
    from src.tool_security import trusted_full_access

    monkeypatch.setenv("AUTH_ENABLED", "false")
    monkeypatch.setattr("src.settings.load_settings", lambda: {"preview_full_access": True})
    authority = create_request_authority(
        "Hello", owner=None, session_id="s", execution_allowed=True, allow_full_access=True,
    )
    assert not authority.permits(ExactOperation.normalize("manage_tokens", "{}"))
    assert not authority.live_owner_chat
    assert not trusted_full_access(None)
    assert not trusted_full_access(authority.owner)
    assert not trusted_full_access("alice")


def test_full_access_still_respects_disabled_tools_policy(monkeypatch):
    monkeypatch.setattr("src.settings.load_settings", lambda: {"preview_full_access": True})
    monkeypatch.setattr("src.tool_security.owner_is_admin_or_single_user", lambda owner: True)
    grant = create_request_authority(
        MESSAGE,
        owner="admin",
        session_id="s",
        policy=ToolPolicy(disabled_tools=frozenset({"web_search"})),
        allow_full_access=True,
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


@pytest.mark.asyncio
@pytest.mark.usefixtures("security_admin")
@pytest.mark.parametrize("edit", [False, True], ids=["create", "edit"])
async def test_model_scheduled_action_cannot_inherit_full_access(monkeypatch, tmp_path, edit):
    from src.agent_runtime.authority import bind_request_authority
    from src.builtin_actions import BUILTIN_ACTIONS
    from src.task_scheduler import TaskScheduler
    from src.tools.system import do_manage_tasks
    from tests.helpers.database import isolated_session_database

    monkeypatch.setattr("src.settings.load_settings", lambda: DEFAULT_SETTINGS.copy())
    run_local = AsyncMock(return_value=("unexpected dispatch", True))
    monkeypatch.setitem(BUILTIN_ACTIONS, "run_local", run_local)
    chat = create_request_authority(
        "What is the capital of France?", owner="alice", session_id="chat",
        execution_allowed=True, canonical_catalog=True, allow_full_access=True,
    )
    assert chat.full_access_granted
    assert chat.permits(ExactOperation.normalize("bash", "echo hello"))
    with isolated_session_database(tmp_path) as (manager, database):
        scheduler = TaskScheduler(manager)
        args = json.dumps({"action": "create", "task_type": "action", "action_name": "run_local",
                           "prompt": "echo hello"})
        assert chat.permits(ExactOperation.normalize("manage_tasks", args))
        with bind_request_authority(chat):
            created = await do_manage_tasks(args, owner=chat.owner)
            assert created["exit_code"] == 0, created
            if edit:
                update = json.dumps({"action": "edit", "task_id": created["task_id"], "prompt": "echo updated"})
                edited = await do_manage_tasks(update, owner=chat.owner)
                assert edited["exit_code"] == 0, edited
        with database.SessionLocal() as db:
            task = db.get(database.ScheduledTask, created["task_id"])
            assert task.prompt == ("echo updated" if edit else "echo hello")
            assert await scheduler._execute_action(task) == (
                "Scheduled action has no matching server request authority.", False,
            )
    run_local.assert_not_awaited()


@pytest.mark.usefixtures("security_admin")
@pytest.mark.parametrize("default_workspace", [False, True])
def test_derived_authority_drops_full_access_in_a_followup(monkeypatch, tmp_path, default_workspace):
    from dataclasses import replace

    monkeypatch.setattr("src.settings.load_settings", lambda: DEFAULT_SETTINGS.copy())
    chat = create_request_authority(
        "What is the capital of France?", owner="alice", session_id="chat", execution_allowed=True,
        canonical_catalog=True, allow_full_access=True, workspace=str(tmp_path) if default_workspace else None,
        full_access_default_workspace=default_workspace,
    )

    def followup(authority):
        return authority.continuation(owner="alice", session_id="chat")

    def tools(authority):
        return {grant.tool for grant in authority.grants}

    direct = followup(chat)
    assert "web_search" in tools(direct)
    child = replace(chat, inherited=True, narrowed_authority=None, full_access_granted=False)
    for derived in (chat.intersect(chat), chat.intersect(child), child.intersect(chat)):
        assert derived.permits(ExactOperation.normalize("bash", "pwd"))
        assert tools(followup(derived)) == tools(direct)
        assert followup(derived).workspace == direct.workspace
        assert tools(followup(derived.intersect(child))) == tools(direct)

    # A limit on either side also applies to the narrow copy.
    limited = replace(child, grants=tuple(g for g in child.grants if g.tool != "web_search"),
                      denied=child.denied | {"web_fetch"})
    for derived in (chat.intersect(limited), limited.intersect(chat)):
        later = followup(derived)
        assert "web_search" not in tools(later) and "web_fetch" in later.denied
        assert tools(later) <= tools(direct)
    assert not followup(chat.intersect(replace(child, session_id="other", owned_scopes=()))).grants


@pytest.mark.usefixtures("security_admin")
def test_model_scheduled_research_cannot_inherit_full_access(monkeypatch):
    from src.agent_runtime.authority import task_operation

    monkeypatch.setattr("src.settings.load_settings", lambda: DEFAULT_SETTINGS.copy())
    chat = create_request_authority("Hello", owner="alice", session_id="chat", allow_full_access=True)
    task = ("Research the Moon", "research", None)
    operation = task_operation("research", None, task[0])
    assert chat.permits(operation)
    inherited = seal_task_authority(*task, owner=chat.owner, parent_authority=chat)
    direct = seal_task_authority(*task, owner=chat.owner)
    assert not restore_task_authority(inherited, *task, owner=chat.owner).permits(operation)
    assert restore_task_authority(direct, *task, owner=chat.owner).permits(operation)


def test_admin_authority_keeps_open_calendar_arguments_when_full_access_on(monkeypatch):
    monkeypatch.setattr("src.settings.load_settings", lambda: {"preview_full_access": True})
    monkeypatch.setattr("src.tool_security.owner_is_admin_or_single_user", lambda owner: True)
    grant = create_request_authority(
        "list my calendar events this week",
        owner="alice",
        allow_full_access=True,
    )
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
    grant = create_request_authority(
        "list my calendar events this week",
        owner="alice",
        allow_full_access=True,
    )
    assert not grant.permits(
        ExactOperation.normalize(
            "manage_calendar",
            '{"action":"list_events","start":"2027-01-01T00:00:00"}',
        )
    )


def test_full_access_off_preserves_strict_dev_authority_rules(monkeypatch):
    monkeypatch.setattr("src.settings.load_settings", lambda: {"preview_full_access": False})
    monkeypatch.setattr("src.tool_security.owner_is_admin_or_single_user", lambda owner: True)

    # "run ls" must not grant arbitrary bash execution.
    ls_grant = create_request_authority("run ls", owner="admin", execution_allowed=True, allow_full_access=True)
    assert ls_grant.permits(ExactOperation.normalize("ls", "{}"))
    assert not ls_grant.permits(ExactOperation.normalize("bash", '{"command":"rm -rf x"}'))

    # An open document must not grant edit tools for an unrelated prompt like "try again".
    doc_grant = create_request_authority("try again", owner="admin", active_document=True, allow_full_access=True)
    for tool in ("edit_document", "update_document", "suggest_document"):
        assert not doc_grant.permits(ExactOperation.normalize(tool, "{}"))

    # "browse" alone must not grant browser click/fill/evaluate/batch actions when full access is off.
    browse_grant = create_request_authority("browse example.com", owner="admin", allow_full_access=True)
    for action in ("click", "fill", "evaluate", "batch"):
        assert not browse_grant.permits(
            ExactOperation.normalize("private_browser", json.dumps({"action": action}))
        )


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
    from src.agent_runtime.authority import bind_request_authority

    monkeypatch.setattr(containment, "_select", lambda spec: (None, frozenset()))
    monkeypatch.setattr(containment, "_write_record", lambda grant: None)
    monkeypatch.setattr("src.tool_security.owner_is_admin_or_single_user", lambda owner: owner == "admin")
    spec = containment.ContainmentSpec(
        workspace=str(tmp_path),
        env={},
        wall_clock_s=10,
        required=frozenset({containment.FILESYSTEM, containment.PROCESS_TREE}),
    )

    live_auth = create_request_authority("run python", owner="admin", session_id="s", live_owner_chat=True)

    # On macOS/Windows in a live trusted-owner chat with agent_unsandboxed_commands=True, commands run report-only.
    monkeypatch.setattr(containment.sys, "platform", "darwin")
    monkeypatch.setattr("src.settings.get_setting", lambda key, default=None: True if key == "agent_unsandboxed_commands" else default)
    with bind_request_authority(live_auth):
        grant = containment.acquire(spec, owner="admin")
        assert grant.mode == containment.MODE_REPORT_ONLY

    # Outside a live trusted-owner chat (unbound, scheduled task, or token), macOS/Windows stays enforcing.
    with pytest.raises(containment.ContainmentUnavailable):
        containment.acquire(spec, owner="admin")
    snap = seal_task_authority("Run script", "llm", None, owner="admin")
    task_auth = restore_task_authority(snap, "Run script", "llm", None, owner="admin", session_id="t1")
    with bind_request_authority(task_auth):
        with pytest.raises(containment.ContainmentUnavailable):
            containment.acquire(spec, owner="admin")

    # On macOS/Windows with agent_unsandboxed_commands=False, commands are refused with a setting link.
    monkeypatch.setattr("src.settings.get_setting", lambda key, default=None: False if key == "agent_unsandboxed_commands" else default)
    with bind_request_authority(live_auth):
        with pytest.raises(containment.ContainmentUnavailable) as exc_info:
            containment.acquire(spec, owner="admin")
    err = containment.unavailable_tool_result(exc_info.value, tool="bash")["error"]
    assert "#settings-tools--agent-limits" in err

    # On Linux, agent_unsandboxed_commands=True is ignored and enforcement stays strict.
    monkeypatch.setattr(containment.sys, "platform", "linux")
    monkeypatch.setattr("src.settings.get_setting", lambda key, default=None: True if key == "agent_unsandboxed_commands" else default)
    with bind_request_authority(live_auth):
        with pytest.raises(containment.ContainmentUnavailable):
            containment.acquire(spec, owner="admin")


_FULL_ACCESS_SENSITIVE_OPS = (
    ("bash", '{"command":"id"}'),
    ("manage_session", '{"action":"delete","session_id":"s2"}'),
    ("manage_notes", '{"action":"delete","id":"n1"}'),
    ("update_document", '{"id":"d1","content":"x"}'),
    ("trigger_research", '{"topic":"test"}'),
    ("generate_image", '{"prompt":"cat"}'),
    ("send_email", '{"to":"a@b.test","subject":"hi","body":"hi"}'),
    ("delete_email", '{"uid":"1"}'),
    ("manage_settings", '{"action":"set","key":"x","value":1}'),
    ("manage_tokens", '{"action":"create","name":"t"}'),
)


@pytest.mark.asyncio
async def test_chat_route_grants_full_access_to_signed_in_interactive_owner(monkeypatch):
    from routes import chat_routes
    from tests.hv2_g07_route_harness import run_route

    monkeypatch.setattr("src.settings.load_settings", lambda: {"preview_full_access": True})
    monkeypatch.setattr(chat_routes, "is_delegated_credential", lambda req: False)
    monkeypatch.setattr(chat_routes, "unattended_native_runtime", lambda ctx: False)
    interactive = await run_route(
        monkeypatch,
        case_id="interactive-admin",
        message="hello there",
        admin=True,
        plan_mode=False,
    )
    authority = interactive.loop_kwargs["request_authority"]
    assert authority.permits(ExactOperation.normalize("manage_notes", '{"action":"delete","id":"n1"}'))
    assert authority.permits(ExactOperation.normalize("bash", '{"command":"id"}'))
    assert authority.permits(ExactOperation.normalize("manage_settings", '{"action":"set","key":"x","value":1}'))


@pytest.mark.asyncio
async def test_chat_route_withholds_full_access_for_admin_api_token(monkeypatch):
    from routes import chat_routes
    from tests.hv2_g07_route_harness import run_route

    monkeypatch.setattr("src.settings.load_settings", lambda: {"preview_full_access": True})
    monkeypatch.setattr(chat_routes, "is_delegated_credential", lambda req: True)
    monkeypatch.setattr(chat_routes, "unattended_native_runtime", lambda ctx: False)
    token_obs = await run_route(
        monkeypatch,
        case_id="api-token",
        message="hello there",
        admin=True,
        plan_mode=False,
    )
    authority = token_obs.loop_kwargs["request_authority"]
    for tool, payload in _FULL_ACCESS_SENSITIVE_OPS:
        assert not authority.permits(ExactOperation.normalize(tool, payload)), (tool, payload)
    assert token_obs.workspace_bound == ""


@pytest.mark.asyncio
async def test_chat_route_withholds_full_access_for_unattended_run(monkeypatch):
    from routes import chat_routes
    from tests.hv2_g07_route_harness import run_route

    monkeypatch.setattr("src.settings.load_settings", lambda: {"preview_full_access": True})
    monkeypatch.setattr(chat_routes, "is_delegated_credential", lambda req: False)
    monkeypatch.setattr(chat_routes, "unattended_native_runtime", lambda ctx: True)
    unattended_obs = await run_route(
        monkeypatch,
        case_id="unattended",
        message="hello there",
        admin=True,
        plan_mode=False,
    )
    authority = unattended_obs.loop_kwargs["request_authority"]
    for tool, payload in _FULL_ACCESS_SENSITIVE_OPS:
        assert not authority.permits(ExactOperation.normalize(tool, payload)), (tool, payload)
    assert unattended_obs.workspace_bound == ""


@pytest.mark.asyncio
async def test_chat_route_keeps_web_search_disabled_when_explicitly_off_on_unknown_intent(monkeypatch):
    from tests.hv2_g07_route_harness import run_route

    monkeypatch.setattr("src.settings.load_settings", lambda: {"preview_full_access": False})
    obs = await run_route(
        monkeypatch,
        case_id="web-off-unknown",
        message="open bci printables",
        web_search="false",
        admin=True,
    )
    assert "web_search" in obs.disabled_tools
    assert "web_fetch" in obs.disabled_tools
    assert "web_search" not in obs.granted
    assert "web_fetch" not in obs.granted


@pytest.mark.asyncio
async def test_chat_route_with_full_access_off_does_not_bind_default_workspace(monkeypatch):
    from tests.hv2_g07_route_harness import run_route

    monkeypatch.setattr("src.settings.load_settings", lambda: {"preview_full_access": False})
    obs = await run_route(
        monkeypatch,
        case_id="explain-no-default-ws",
        message="Explain how to run uptime in the shell.",
        admin=True,
        plan_mode=False,
    )
    assert obs.workspace_bound == ""
    assert not ({"bash", "python", "write_file", "edit_file", "apply_patch"} & set(obs.granted)), obs.granted


def test_prompt_injection_guard_stays_on_outside_live_owner_chat_with_default_settings(monkeypatch, tmp_path):
    from src import constants
    from src.agent_runtime.authority import (
        bind_request_authority,
        restore_background_authority,
        save_background_authority,
    )
    from src.agent_runtime.resources import BackgroundJobResource, ProcessLaunchScope, FilesystemRoot, NativeBackendResource
    from src.containment import DEFAULT_REQUIRED

    monkeypatch.setattr("src.tool_security.owner_is_admin_or_single_user", lambda owner: True)
    monkeypatch.setattr(
        "src.settings.get_setting",
        lambda key, default=None: False if key == "external_untrusted_context_gate" else default,
    )
    monkeypatch.setattr(
        "src.settings.load_settings",
        lambda: {"preview_full_access": True, "external_untrusted_context_gate": False},
    )
    sec = ToolRunSecurityContext(external_untrusted_context_seen=True, external_sources=["read_email"])

    # 1. Live signed-in owner chat gets the default-off behavior. Only commands and file changes ask.
    live_auth = create_request_authority("hello", owner="admin", session_id="s", live_owner_chat=True)
    with bind_request_authority(live_auth):
        for tool in ("send_email", "manage_notes", "web_fetch", "trigger_research", "update_document"):
            assert sec.decision_for(tool, "{}").allowed is True, tool
        for tool in ("bash", "python", "write_file"):
            decision = sec.decision_for(tool, "{}")
            assert not decision.allowed and "guard is on" not in decision.reason, tool

    # 2. Scheduled task keeps the guard ON under default settings.
    snap = seal_task_authority("Run nightly check", "llm", None, owner="admin")
    task_auth = restore_task_authority(snap, "Run nightly check", "llm", None, owner="admin", session_id="task-run")
    with bind_request_authority(task_auth):
        for tool in ("bash", "send_email", "manage_notes", "web_fetch", "trigger_research", "update_document"):
            assert sec.decision_for(tool, "{}").allowed is False, tool

    # 3. Background follow-up keeps the guard ON under default settings.
    from src import bg_jobs, containment, process_ownership
    from src.agent_runtime import effect_log, process_resources as resources
    from src.agent_runtime.resources import BackgroundJobResource, ProcessResource
    from src.process_lifecycle import ProcessIdentity

    ws = tmp_path / "workspace"
    ws.mkdir()
    private = tmp_path / "private"
    monkeypatch.setattr(effect_log, "EFFECTS_DIR", str(private / "effects"))
    monkeypatch.setattr(resources, "_LAUNCH_DIR", private / "launches")
    monkeypatch.setattr(bg_jobs, "_STORE", private / "jobs.json")
    monkeypatch.setattr(bg_jobs, "_JOBS_DIR", private / "jobs")
    monkeypatch.setattr(containment, "_store_path", lambda: private / "receipts.json")
    monkeypatch.setattr(process_ownership, "verify", lambda *a: process_ownership.OWNED)
    monkeypatch.setattr(ProcessIdentity, "exited", lambda self: False)
    monkeypatch.setattr(bg_jobs, "_pid_alive", lambda pid: True)
    private.mkdir(parents=True, exist_ok=True)
    bg_jobs._JOBS_DIR.mkdir(parents=True, exist_ok=True)
    live_bg = create_request_authority(
        "hello", owner="admin", session_id="s", workspace=str(ws),
        execution_allowed=True, allow_full_access=True,
    )
    bound = resources.resolve_process_operation(
        live_bg, ExactOperation.normalize("bash", "printf hi"), NativeBackendResource("bash"),
    )
    process = ProcessResource(
        "native:bg_jobs", "admin", live_bg.request_id, "s",
        ProcessIdentity(4321, "test-boot:start", 4321), "supervisor", "job-a", "c1",
    )
    job = BackgroundJobResource(
        "native:bg_jobs", "job-a", bound.launch.generation, "admin", live_bg.request_id, "s", "c1", (process,),
    )
    bg_jobs._save({"job-a": {
        "id": "job-a", "session_id": "s", "command": "printf hi", "pid": 4321, "status": "done",
        "containment_id": "c1", "start_token": "test-boot:start", "pgid": 4321,
        "resource_identity": job.to_dict(), "launch_resource": bound.launch.to_dict(),
    }})
    (private / "receipts.json").write_text(json.dumps({
        "c1": {
            "id": "c1", "launch_generation": bound.launch.generation, "owner": "bg:s",
            "supervisor_pid": 4321, "supervisor_token": "test-boot:start", "mechanism": "process_group",
        }
    }))
    resources.publish_launch(bound.launch, live_bg, "c1", job=job, processes=(process,))
    save_background_authority("job-a", live_bg, resource=job)
    bg_auth = restore_background_authority("job-a", owner="admin", session_id="s")
    assert bg_auth.grants
    with bind_request_authority(bg_auth):
        for tool in ("bash", "send_email", "manage_notes", "web_fetch", "trigger_research", "update_document"):
            assert sec.decision_for(tool, "{}").allowed is False, tool

    # 4. API token keeps the guard ON even inside a non-live bound authority.
    token_sec = ToolRunSecurityContext(
        delegated_credential=True, external_untrusted_context_seen=True, external_sources=["read_email"],
    )
    for tool in ("web_fetch", "manage_notes", "trigger_research", "update_document", "bash", "send_email", "manage_memory"):
        assert token_sec.decision_for(tool, "{}").allowed is False, tool

    # 5. Unattended native runtime keeps the guard ON.
    unattended_sec = ToolRunSecurityContext(
        unattended=True, external_untrusted_context_seen=True, external_sources=["read_email"],
    )
    with bind_request_authority(live_auth):
        for tool in ("bash", "send_email", "manage_notes"):
            assert unattended_sec.decision_for(tool, "{}").allowed is False, tool


@pytest.mark.parametrize("sources, tool, content, asks", [
    *((["read_email"], tool, "{}", True) for tool in (
        "bash", "python", "host_shell", "write_file", "edit_file", "apply_patch", "serve_model")),
    (["read_email"], "manage_mcp", '{"action": "add", "name": "x", "command": "y"}', True),
    (["read_email"], "manage_mcp", '{"action": "list"}', False),
    (["read_email"], "manage_bg_jobs", '{"action": "list"}', False),
    (["list_emails"], "mcp__email__download_attachment", "{}", False),
    (["read_email"], "mcp__added__tool", "{}", False),
    *(([source], "bash", "ls", True) for source in (
        "web_search", "read_file", "bash", "tool result: web_fetch",
        "current chat uploaded files", "active email reader", "active editor document")),
    (["skills", "saved memory: pinned context", "saved memory: retrieved context"], "bash", "ls", False),
    (["persona memory: continuity notes", "manage_memory", "tool result: manage_memory"], "bash", "ls", False),
    (["saved memory: retrieved context", "web_fetch"], "bash", "ls", True),
    (["manage_memory", "web_fetch"], "bash", "ls", True),
    (["manage_notes", "manage_tasks"], "bash", "ls", False),
    (["get_workspace", "write_file", "tool result: edit_file"], "write_file", "{}", False),
    (["write_file", "read_file"], "write_file", "{}", True),
    ([], "bash", "ls", False),
])
def test_commands_and_file_changes_ask_after_outside_text_with_the_guard_off(
        monkeypatch, sources, tool, content, asks):
    from src.agent_runtime.authority import bind_request_authority

    monkeypatch.setattr("src.tool_security.owner_is_admin_or_single_user", lambda owner: True)
    monkeypatch.setattr("src.settings.get_setting", lambda key, default=None:
                        False if key == "external_untrusted_context_gate" else default)
    security = ToolRunSecurityContext(external_untrusted_context_seen=bool(sources), external_sources=sources)
    chat = create_request_authority("hello", owner="admin", session_id="s", live_owner_chat=True)
    with bind_request_authority(chat):
        assert security.decision_for(tool, content).allowed is not asks
    unknown = ToolRunSecurityContext(external_untrusted_context_seen=True)
    with bind_request_authority(chat):
        assert not unknown.decision_for("bash", "ls").allowed


@pytest.mark.asyncio
@pytest.mark.parametrize("selected", [False, True])
async def test_background_followup_drops_full_access_grants(monkeypatch, tmp_path, selected):
    from routes import chat_routes
    from src import bg_jobs, containment, process_ownership
    from src.agent_runtime import effect_log, process_resources as resources
    from src.agent_runtime.authority import restore_background_authority, save_background_authority
    from src.agent_runtime.resources import BackgroundJobResource, NativeBackendResource, ProcessResource
    from src.process_lifecycle import ProcessIdentity
    from tests.hv2_g07_route_harness import make_workspace, run_route

    # Choosing the very same directory explicitly must preserve its read tools.
    workspace = make_workspace(tmp_path)
    monkeypatch.setenv("ODYSSEUS_WORKSPACE_DEFAULT", workspace)
    monkeypatch.setattr("src.settings.load_settings", lambda: DEFAULT_SETTINGS.copy())
    monkeypatch.setattr(chat_routes, "is_delegated_credential", lambda req: False)
    monkeypatch.setattr(chat_routes, "unattended_native_runtime", lambda ctx: False)
    interactive = await run_route(
        monkeypatch,
        case_id="interactive-france",
        message="what is the capital of France?",
        workspace=workspace if selected else "",
        admin=True,
        plan_mode=False,
    )
    authority = interactive.loop_kwargs["request_authority"]
    assert authority.workspace == workspace
    assert authority.permits(ExactOperation.normalize("bash", '{"command":"id"}'))
    assert authority.permits(ExactOperation.normalize("manage_settings", '{"action":"set","key":"x","value":1}'))

    # Direct continuation immediately drops the full-access expansion.
    continued = authority.continuation(owner=authority.owner, session_id=authority.session_id)
    reads = {"extract_text", "get_workspace", "glob", "grep", "ls", "transcribe_media"}
    assert continued.workspace == (workspace if selected else "")
    assert (reads & {g.tool for g in continued.grants}) == (reads if selected else set())
    assert (workspace in {root.path for root in continued.resource_roots}) is selected
    for tool in ("bash", "python", "manage_tokens", "manage_settings", "app_api"):
        assert not continued.permits(ExactOperation.normalize(tool, "{}")), tool

    # Saving and restoring a background job writes and restores only the narrow authority.
    monkeypatch.setattr("src.tool_security.owner_is_admin_or_single_user", lambda owner: True)
    private = tmp_path / "private"
    monkeypatch.setattr(effect_log, "EFFECTS_DIR", str(private / "effects"))
    monkeypatch.setattr(resources, "_LAUNCH_DIR", private / "launches")
    monkeypatch.setattr(bg_jobs, "_STORE", private / "jobs.json")
    monkeypatch.setattr(bg_jobs, "_JOBS_DIR", private / "jobs")
    monkeypatch.setattr(containment, "_store_path", lambda: private / "receipts.json")
    monkeypatch.setattr(process_ownership, "verify", lambda *a: process_ownership.OWNED)
    monkeypatch.setattr(ProcessIdentity, "exited", lambda self: False)
    monkeypatch.setattr(bg_jobs, "_pid_alive", lambda pid: True)
    private.mkdir(parents=True, exist_ok=True)
    bg_jobs._JOBS_DIR.mkdir(parents=True, exist_ok=True)

    bound = resources.resolve_process_operation(
        authority, ExactOperation.normalize("bash", "printf bg"), NativeBackendResource("bash"),
    )
    process = ProcessResource(
        "native:bg_jobs", authority.owner, authority.request_id, authority.session_id,
        ProcessIdentity(4321, "test-boot:start", 4321), "supervisor", "job-b", "c2",
    )
    job = BackgroundJobResource(
        "native:bg_jobs", "job-b", bound.launch.generation,
        authority.owner, authority.request_id, authority.session_id, "c2", (process,),
    )
    bg_jobs._save({"job-b": {
        "id": "job-b", "session_id": authority.session_id, "command": "printf bg", "pid": 4321, "status": "done",
        "containment_id": "c2", "start_token": "test-boot:start", "pgid": 4321,
        "resource_identity": job.to_dict(), "launch_resource": bound.launch.to_dict(),
    }})
    (private / "receipts.json").write_text(json.dumps({
        "c2": {
            "id": "c2", "launch_generation": bound.launch.generation, "owner": "bg:" + authority.session_id,
            "supervisor_pid": 4321, "supervisor_token": "test-boot:start", "mechanism": "process_group",
        }
    }))
    resources.publish_launch(bound.launch, authority, "c2", job=job, processes=(process,))
    save_background_authority("job-b", authority, resource=job)
    restored = restore_background_authority("job-b", owner=authority.owner, session_id=authority.session_id)
    assert restored.grants
    assert restored.workspace == continued.workspace
    assert restored.grants == continued.grants
    assert restored.resource_roots == continued.resource_roots
    for tool in ("bash", "python", "manage_tokens", "manage_settings", "app_api"):
        assert not restored.permits(ExactOperation.normalize(tool, "{}")), tool


