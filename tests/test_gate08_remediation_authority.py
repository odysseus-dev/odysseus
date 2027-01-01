"""Gate 08 remediation F2/F4: sealed approvability, fail-closed execution default, persistence.

``RequestAuthority.approvable`` is sealed at ingress from the request's own words. The
dispatcher requires it whether or not a turn contract is bound, so an unrelated
high-impact operation never receives an approval card. Executors are inert.
"""
import json
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from src import tool_execution as te
from src.agent_runtime.authority import (
    ExactOperation, RequestAuthority, active_request_authority, create_request_authority,
    with_request_authority,
)
from src.tool_approvals import tool_approval_store
from src.tool_capabilities import ToolRunSecurityContext
from src.tool_types import ToolBlock

ADMIN_TOOLS = ("manage_tokens", "manage_settings", "manage_endpoints", "manage_mcp", "manage_webhooks")


@pytest.fixture(autouse=True)
def _strict_authority_safeguard_enabled(monkeypatch):
    """Keep dev's strict per-request authority assertions under safeguard-on mode."""
    import src.tool_security as tool_security
    monkeypatch.setattr(tool_security, "_full_access_setting_enabled", lambda: False)


@pytest.fixture
def inert(monkeypatch):
    import src.tool_security as tool_security
    monkeypatch.setattr(tool_security, "owner_is_admin_or_single_user", lambda owner: owner == "alice")
    executor = AsyncMock(return_value=("inert", {"output": "inert", "exit_code": 0}))
    monkeypatch.setattr(te, "_execute_tool_block_impl", executor)
    before = set(tool_approval_store._pending)
    yield executor
    for approval_id in set(tool_approval_store._pending) - before:
        pending = tool_approval_store.peek(approval_id)
        if pending is not None:
            tool_approval_store.consume(approval_id, decision="deny", owner=pending.owner, session_id=pending.session_id)


async def dispatch(authority, tool, args, *, owner=None, exact=None):
    return await te.execute_tool_block(
        ToolBlock(tool, args if isinstance(args, str) else json.dumps(args)),
        owner=owner or authority.owner, session_id=authority.session_id, workspace=authority.workspace,
        request_authority=authority, security_context=ToolRunSecurityContext(), exact_approval=exact)


# ---------------------------------------------------------------- F2: unbound dispatcher admission
@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["Summarize this note for me.", "List the available models.", "hello", "What is 2+2?"])
@pytest.mark.parametrize("tool,args", [("manage_tokens", {"action": "create", "name": "x"}),
                                       ("manage_settings", {"action": "set", "key": "k", "value": "v"}),
                                       ("manage_endpoints", {"action": "add"}),
                                       ("manage_webhooks", {"action": "create"}),
                                       ("manage_mcp", {"action": "add"})])
async def test_unrelated_requests_never_receive_an_administrative_card(inert, text, tool, args):
    authority = create_request_authority(text, owner="alice", session_id="f2")
    assert not authority.approvable & set(ADMIN_TOOLS)
    _, result = await dispatch(authority, tool, args)
    assert result.get("blocked") and not result.get("approval_required"), result
    inert.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_named_administrative_subject_is_approvable_for_that_subject_only(inert):
    settings = create_request_authority("Change my settings", owner="alice", session_id="f2s")
    assert settings.approvable & set(ADMIN_TOOLS) == {"manage_settings"}
    _, card = await dispatch(settings, "manage_settings", {"action": "set", "key": "k", "value": "v"})
    assert card.get("approval_required") and card["ask_user"]["action"]["tool"] == "manage_settings"
    assert len(card["ask_user"]["options"]) == 2
    _, other = await dispatch(settings, "manage_tokens", {"action": "create", "name": "x"})
    assert other.get("blocked") and not other.get("approval_required")
    tokens = create_request_authority("List my API tokens", owner="alice", session_id="f2t")
    assert tokens.approvable & set(ADMIN_TOOLS) == {"manage_tokens"}
    _, card = await dispatch(tokens, "manage_tokens", {"action": "list"})
    assert card.get("approval_required")
    inert.assert_not_awaited()


@pytest.mark.asyncio
async def test_endpoint_wording_does_not_open_credentials_or_webhooks(inert):
    authority = create_request_authority("Update the endpoint settings", owner="alice", session_id="f2e")
    assert authority.approvable & set(ADMIN_TOOLS) == {"manage_endpoints", "manage_settings"}


@pytest.mark.asyncio
@pytest.mark.parametrize("text,action,expect_card", [
    ("List my notes.", "delete", False),
    ("Add a note: buy milk", "delete", False),
    ("Delete my note about taxes.", "delete", True),
])
async def test_destructive_actions_of_multiplexed_tools_need_a_destructive_request(inert, text, action, expect_card):
    authority = create_request_authority(text, owner="alice", session_id="f2n")
    _, result = await dispatch(authority, "manage_notes", {"action": action, "id": "note-1"})
    assert not result.get("approval_required")  # no such record: a card needs a resolvable target
    # The request decides whether the action is even approvable; an unresolved target is a
    # separate, later refusal.
    assert ("manage_notes" in authority.approvable) is expect_card
    assert (result.get("failure_kind") == "approval_target_unavailable") is expect_card, result
    assert result.get("blocked")
    inert.assert_not_awaited()


@pytest.mark.asyncio
async def test_non_admin_delegated_and_child_authority_never_receive_cards(inert):
    mine = create_request_authority("Change my settings", owner="bob", session_id="f2b")
    _, non_admin = await dispatch(mine, "manage_settings", {"action": "set", "key": "k", "value": "v"})
    assert non_admin.get("blocked") and not non_admin.get("approval_required")
    alice = create_request_authority("Change my settings", owner="alice", session_id="f2c")
    _, child = await dispatch(replace(alice, inherited=True), "manage_settings", {"action": "set", "key": "k", "value": "v"})
    assert child.get("blocked") and not child.get("approval_required")
    _, delegated = await te.execute_tool_block(
        ToolBlock("manage_settings", json.dumps({"action": "set", "key": "k", "value": "v"})), owner="alice",
        session_id="f2c", workspace=alice.workspace, request_authority=alice,
        security_context=ToolRunSecurityContext(delegated_credential=True))
    assert delegated.get("blocked") and not delegated.get("approval_required")
    inert.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_explicit_administrative_approval_still_executes_once(inert):
    authority = create_request_authority("Change my settings", owner="alice", session_id="f2x")
    args = {"action": "set", "key": "k", "value": "v"}
    _, card = await dispatch(authority, "manage_settings", args)
    exact = tool_approval_store.consume(card["ask_user"]["approval_id"], decision="approve", owner="alice", session_id="f2x")
    pending = exact.pending
    _, done = await dispatch(authority, pending.tool_name, pending.content, exact=exact)
    assert done.get("exit_code") == 0 and inert.await_count == 1
    _, replay = await dispatch(authority, pending.tool_name, pending.content, exact=exact)
    assert replay.get("blocked") and inert.await_count == 1


def test_an_explicit_lan_host_lookup_stays_approvable_never_granted():
    context = {"surface": "odysseus-tui", "host_shell_bridge": {"url": "http://host.docker.internal:17654/run", "token": "t" * 20}}
    authority = create_request_authority("find ajax local ip on the LAN", owner="alice", session_id="lan",
                                         client_runtime_context=context, execution_allowed=True)
    assert "host_shell" in authority.approvable
    assert not authority.permits(ExactOperation.normalize("host_shell", "ip neigh"))


# ---------------------------------------------------------------- F4: execution default
def _capture(owner, text, **kwargs):
    seen = {}

    from src.agent_runtime.authority import MISSING_AUTHORITY

    @with_request_authority
    async def run(*, messages, owner=None, session_id=None, workspace=None, request_authority=MISSING_AUTHORITY, **_):
        seen["authority"] = active_request_authority()
        yield "data: [DONE]\n\n"

    async def go():
        async for _ in run(messages=[{"role": "user", "content": text}], owner=owner, session_id="f4",
                           workspace=kwargs.get("workspace"), **{k: v for k, v in kwargs.items() if k != "workspace"}):
            pass
        return seen["authority"]

    import asyncio
    return asyncio.run(go())


def _executes(authority):
    return authority.permits(ExactOperation.normalize("bash", "pytest"))


@pytest.mark.parametrize("owner", ["alice", "bob", None])
def test_decorator_never_derives_execution_from_administrator_identity(monkeypatch, tmp_path, owner):
    import src.agent_runtime.authority as module
    import src.tool_security as tool_security
    monkeypatch.setattr(tool_security, "owner_is_admin_or_single_user", lambda who: who == "alice")
    monkeypatch.setattr(module, "owner_is_admin_or_single_user", lambda who: who == "alice")
    assert not _executes(_capture(owner, "Run pytest", workspace=str(tmp_path)))


def test_execution_requires_the_explicit_validated_input(tmp_path):
    admin_disabled = create_request_authority("Run pytest", owner="alice", workspace=str(tmp_path), execution_allowed=False)
    admin_enabled = create_request_authority("Run pytest", owner="alice", workspace=str(tmp_path), execution_allowed=True)
    missing_context = create_request_authority("Run pytest", owner="alice", workspace=str(tmp_path))
    assert not _executes(admin_disabled) and not _executes(missing_context)
    assert _executes(admin_enabled)
    # Only the real boolean enables it; a truthy string from a client is not an input.
    assert not _executes(create_request_authority("Run pytest", owner="alice", workspace=str(tmp_path), execution_allowed="true"))


def test_delegated_authority_cannot_exceed_its_parent(tmp_path):
    parent = create_request_authority("Run pytest", owner="alice", workspace=str(tmp_path), execution_allowed=False)
    child = create_request_authority("Run pytest", owner="alice", workspace=str(tmp_path), execution_allowed=True)
    merged = parent.intersect(child)
    assert merged.inherited and not _executes(merged) and merged.approvable == frozenset()


# ---------------------------------------------------------------- persistence of the sealed set
def test_approvable_round_trips_and_older_snapshots_restore_fail_closed():
    authority = create_request_authority("Send an email to Bob.", owner="alice", session_id="p")
    assert "send_email" in authority.approvable
    document = authority.to_dict()
    assert document["version"] == 9 and "send_email" in document["approvable"]
    assert RequestAuthority.from_dict(json.loads(json.dumps(document))).approvable == authority.approvable
    legacy = {k: v for k, v in document.items() if k != "approvable"}
    legacy["version"] = 5
    assert RequestAuthority.from_dict(legacy).approvable == frozenset()
    tampered = dict(document, approvable=["mcp__email__send_email"])  # not the canonical identity
    with pytest.raises(ValueError):
        RequestAuthority.from_dict(tampered)


def test_the_sealed_set_is_part_of_the_approval_digest():
    authority = create_request_authority("Send an email to Bob.", owner="alice", session_id="digest")
    widened = replace(authority, approvable=authority.approvable | {"delete_email"})
    assert authority.to_dict() != widened.to_dict()


@pytest.mark.parametrize("text", ["Extract Table 2 from /workspace/paper.pdf using pdf_extract.", "Convert data.csv to JSON."])
def test_file_processing_in_a_workspace_keeps_execution_only_with_the_explicit_input(tmp_path, text):
    enabled = create_request_authority(text, owner="alice", workspace=str(tmp_path), execution_allowed=True)
    disabled = create_request_authority(text, owner="alice", workspace=str(tmp_path), execution_allowed=False)
    assert {"bash", "python", "write_file"} <= {g.tool for g in enabled.grants}
    assert not {"bash", "python", "write_file"} & {g.tool for g in disabled.grants}


@pytest.mark.parametrize("text", ["Add a note: cancel the gym membership", "Add a note to cancel the gym membership",
                                  "Create a task to delete the old backups", "Remember that I need to remove the stale branch"])
def test_the_content_of_a_created_item_is_not_a_destructive_instruction(text):
    authority = create_request_authority(text, owner="alice", session_id="content")
    assert not authority.approvable & {"manage_notes", "manage_tasks", "manage_memory"}


@pytest.mark.parametrize("text,tools", [
    ("Create a note about the project.", {"manage_notes"}),
    ("Create a calendar event for the project kickoff.", {"manage_calendar"}),
    ("Install the new skill package.", {"manage_skills"}),
    ("Check my inbox for the build report.", {"read_email", "search_emails", "list_emails"}),
])
def test_personal_service_requests_keep_their_family_in_a_workspace(tmp_path, text, tools):
    from backend.agent.capabilities import workspace_presentation
    assert not workspace_presentation(text)
    authority = create_request_authority(text, owner="alice", workspace=str(tmp_path), execution_allowed=True)
    assert tools & {g.tool for g in authority.grants}, sorted(g.tool for g in authority.grants)


@pytest.mark.asyncio
@pytest.mark.parametrize("admin,plan_mode,expect_execution", [
    (True, False, True),    # administrator, agent mode: the explicit input is true
    (False, False, False),  # non-administrator: never
    (True, True, False),    # plan mode: never
])
async def test_the_chat_route_supplies_execution_only_for_an_administrator_outside_plan_mode(
        monkeypatch, tmp_path, admin, plan_mode, expect_execution):
    from tests.hv2_g07_route_harness import make_workspace, run_route
    obs = await run_route(monkeypatch, case_id="exec-route", message="Fix the failing tests in my repo",
                          workspace=make_workspace(tmp_path), session_model="gpt-4o",
                          endpoint_url="http://127.0.0.1:9/v1", admin=admin, plan_mode=plan_mode)
    execution = {"bash", "python", "write_file", "edit_file"}
    assert bool(execution & set(obs.granted)) is expect_execution, obs.granted
    assert bool(execution & set(obs.offered)) is expect_execution, obs.offered


# ---------------------------------------------------------------- explicit shell medium
_EXPLICIT_SHELL = (
    "In the shell, show me the uptime.",
    "Open a terminal and show disk usage.",
    "Via the shell, list open ports.",
    "Use the terminal to show disk usage.",
    "Check disk usage with the shell.",
    "Run uptime in the shell.",
    "In the terminal, execute uptime.",
    "In the shell, run uptime and explain how it works.",
)
_NOT_EXECUTION = (
    "ping 8.8.8.8",
    "Please don't use the shell, just read the file.",
    "In the shell, do not run anything.",
    'He said "in the shell, show me the uptime."',
    "I will use the shell tomorrow.",
    "Dont run uptime",
)


def _execution_view(text, **kwargs):
    authority = create_request_authority(text, owner="alice", session_id="shell", **kwargs)
    return (
        frozenset(grant.tool for grant in authority.grants),
        frozenset(authority.approvable),
        authority,
    )


@pytest.mark.parametrize("text", _EXPLICIT_SHELL)
@pytest.mark.parametrize("execution_allowed", [True, False])
def test_naming_the_shell_matches_an_explicit_run(text, execution_allowed):
    """These requests are explicit execution, not the bare-verb loss in decision 6."""
    phrase = _execution_view(text, execution_allowed=execution_allowed)
    baseline = _execution_view("run uptime", execution_allowed=execution_allowed)
    assert phrase[:2] == baseline[:2]
    authority = phrase[2]
    assert authority.permits(ExactOperation.normalize("bash", "uptime")) is execution_allowed
    assert "host_shell" in authority.approvable
    assert not authority.permits(ExactOperation.normalize("host_shell", "uptime"))


@pytest.mark.parametrize("text", _NOT_EXECUTION)
def test_negated_quoted_future_and_bare_commands_do_not_grant_execution(text):
    grants, approvable, authority = _execution_view(text, execution_allowed=True)
    assert "bash" not in grants and "python" not in grants and "host_shell" not in approvable
    assert not authority.permits(ExactOperation.normalize("bash", "uptime"))
    assert not authority.permits(ExactOperation.normalize("host_shell", "uptime"))


@pytest.mark.asyncio
@pytest.mark.parametrize("text", _EXPLICIT_SHELL)
async def test_explicit_shell_executes_only_with_permission_and_host_shell_stays_unrun(inert, text):
    allowed = create_request_authority(text, owner="alice", session_id="shell-on", execution_allowed=True)
    refused = create_request_authority(text, owner="alice", session_id="shell-off", execution_allowed=False)
    _, ran = await dispatch(allowed, "bash", "uptime")
    assert ran.get("exit_code") == 0 and inert.await_count == 1
    _, blocked = await dispatch(refused, "bash", "uptime")
    assert blocked.get("blocked") and not blocked.get("approval_required") and inert.await_count == 1
    _, host = await dispatch(allowed, "host_shell", "uptime")
    assert host.get("blocked") and inert.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("admin,plan_mode,expect_execution", [
    (True, False, True),
    (False, False, False),
    (True, True, False),
])
async def test_shell_medium_on_the_chat_route_keeps_owner_and_plan_limits(
        monkeypatch, admin, plan_mode, expect_execution):
    from tests.hv2_g07_route_harness import run_route
    obs = await run_route(
        monkeypatch, case_id="shell-medium", message="In the shell, show me the uptime.",
        session_model="gpt-4o", endpoint_url="http://127.0.0.1:9/v1", admin=admin, plan_mode=plan_mode)
    assert ("bash" in obs.granted) is expect_execution, obs.granted
    assert ("bash" in obs.offered) is expect_execution, obs.offered


@pytest.mark.asyncio
async def test_delegated_shell_request_follows_the_same_restriction_as_an_explicit_run(inert):
    outcomes = []
    for text in ("run uptime", "In the shell, show me the uptime."):
        authority = create_request_authority(text, owner="alice", session_id="shell-d", execution_allowed=True)
        before = inert.await_count
        _, result = await te.execute_tool_block(
            ToolBlock("bash", "uptime"), owner="alice", session_id=authority.session_id,
            workspace=authority.workspace, request_authority=authority,
            security_context=ToolRunSecurityContext(delegated_credential=True))
        outcomes.append((result.get("blocked"), result.get("approval_required"), inert.await_count - before))
    assert outcomes[0] == outcomes[1]


# ---------------------------------------------------------------- legacy snapshot revalidation
def _legacy_llm_snapshot(prompt, workspace, *, extra_tools, execution_allowed):
    authority = create_request_authority(
        prompt, owner="alice", session_id="legacy-session", workspace=str(workspace),
        execution_allowed=execution_allowed)
    document = authority.to_dict()
    document["version"] = 5
    document.pop("approvable", None)
    for tool in extra_tools:
        if all(grant["tool"] != tool for grant in document["grants"]):
            document["grants"].append({"tool": tool, "actions": None, "inputs": None})
    return json.dumps({"task_input": [prompt, "llm", None], "authority": document})


def _patch_admin(monkeypatch, allowed):
    monkeypatch.setattr(
        "src.agent_runtime.authority.owner_is_admin_or_single_user",
        lambda owner: allowed and owner == "alice")


@pytest.mark.asyncio
async def test_restored_v5_workspace_task_cannot_execute_grants_gate08_would_refuse(inert, tmp_path, monkeypatch):
    from src.agent_runtime.authority import restore_task_authority, seal_task_authority
    _patch_admin(monkeypatch, True)
    prompt = "ping the router"
    snapshot = _legacy_llm_snapshot(
        prompt, tmp_path, extra_tools=("bash", "python", "host_shell", "write_file"), execution_allowed=True)
    fresh = create_request_authority(prompt, owner="alice", session_id="fresh", workspace=str(tmp_path),
                                     execution_allowed=True)
    restored = restore_task_authority(snapshot, prompt, "llm", None, owner="alice", session_id="legacy-session")
    assert not fresh.permits(ExactOperation.normalize("bash", "ping 192.0.2.1"))
    assert "host_shell" not in fresh.approvable
    for tool, content in (("bash", "ping 192.0.2.1"), ("python", "print(1)"), ("host_shell", "uptime"),
                          ("write_file", {"path": "x.txt", "content": "no"})):
        assert not restored.permits(ExactOperation.normalize(tool, content if isinstance(content, str) else json.dumps(content)))
        _, result = await dispatch(restored, tool, content)
        assert result.get("blocked") and not result.get("approval_required"), (tool, result)
    inert.assert_not_awaited()
    # A version 6 seal of a real action is not rewritten on restore.
    sealed = seal_task_authority("printf requested", "action", "run_local", owner="alice")
    current = restore_task_authority(sealed, "printf requested", "action", "run_local", owner="alice")
    assert current.permits(ExactOperation.normalize("bash", "printf requested"))


@pytest.mark.asyncio
async def test_restored_v5_keeps_a_grant_the_current_policy_still_gives(inert, tmp_path, monkeypatch):
    from src.agent_runtime.authority import restore_task_authority
    _patch_admin(monkeypatch, True)
    prompt = "run uptime"
    snapshot = _legacy_llm_snapshot(prompt, tmp_path, extra_tools=("send_email", "host_shell"), execution_allowed=True)
    restored = restore_task_authority(snapshot, prompt, "llm", None, owner="alice", session_id="legacy-session")
    assert restored.permits(ExactOperation.normalize("bash", "uptime"))
    assert not restored.permits(ExactOperation.normalize(
        "send_email", json.dumps({"to": "bob@example.invalid", "subject": "hi", "body": "x"})))
    assert "send_email" not in restored.approvable and "host_shell" not in restored.approvable
    _, ran = await dispatch(restored, "bash", "uptime")
    assert ran.get("exit_code") == 0 and inert.await_count == 1
    _, blocked = await dispatch(restored, "send_email", {"to": "bob@example.invalid", "subject": "hi", "body": "x"})
    assert blocked.get("blocked") and inert.await_count == 1


def test_restored_v5_non_admin_llm_task_does_not_keep_execution(tmp_path, monkeypatch):
    from src.agent_runtime.authority import restore_task_authority
    _patch_admin(monkeypatch, False)
    prompt = "run uptime"
    snapshot = _legacy_llm_snapshot(prompt, tmp_path, extra_tools=(), execution_allowed=True)
    restored = restore_task_authority(snapshot, prompt, "llm", None, owner="alice", session_id="legacy-session")
    assert not restored.permits(ExactOperation.normalize("bash", "uptime"))


def test_restored_v5_action_keeps_its_exact_command(monkeypatch):
    from src.agent_runtime.authority import restore_task_authority, seal_task_authority, task_operation
    _patch_admin(monkeypatch, False)
    sealed = json.loads(seal_task_authority("printf requested", "action", "run_local", owner="alice"))
    sealed["authority"]["version"] = 5
    sealed["authority"].pop("approvable", None)
    restored = restore_task_authority(json.dumps(sealed), "printf requested", "action", "run_local", owner="alice")
    assert restored.permits(task_operation("action", "run_local", "printf requested"))
    assert not restored.permits(ExactOperation.normalize("bash", "printf other"))
    assert restored.approvable == frozenset()


# ---------------------------------------------------------------- final acceptance A-4: explanations execute nothing
_EXPLANATIONS = (
    "Explain how to run uptime in the shell.",
    "How do I use bash to check disk usage?",
    "Describe how to delete a file using the terminal.",
    "Describe how to read a file in the terminal.",
    "Can you explain how to run uptime in the shell?",
    "Tell me how to open a terminal and show disk usage.",
    "In the shell, explain how uptime works.",
    "Why would I use the terminal to run uptime?",
)
_EXECUTION_TOOLS = frozenset({"bash", "python", "write_file", "edit_file", "apply_patch", "host_shell", "manage_bg_jobs"})


@pytest.mark.parametrize("text", _EXPLANATIONS)
@pytest.mark.parametrize("workspace", [False, True])
def test_a_request_to_explain_execution_grants_and_seals_none(text, workspace, tmp_path):
    authority = create_request_authority(
        text, owner="alice", session_id="explain", workspace=str(tmp_path) if workspace else None,
        execution_allowed=True)
    assert not {grant.tool for grant in authority.grants} & _EXECUTION_TOOLS, sorted(g.tool for g in authority.grants)
    assert not set(authority.approvable) & _EXECUTION_TOOLS, sorted(authority.approvable)


@pytest.mark.asyncio
@pytest.mark.parametrize("text", _EXPLANATIONS)
async def test_the_dispatcher_refuses_every_execution_tool_after_an_explanation_request(inert, text):
    authority = create_request_authority(text, owner="alice", session_id="explain-d", execution_allowed=True)
    for tool, args in (("bash", "uptime"), ("python", "print(1)"),
                       ("write_file", {"path": "x.txt", "content": "no"}),
                       ("edit_file", {"path": "x.txt", "old_string": "a", "new_string": "b"}),
                       ("host_shell", "uptime")):
        _, result = await dispatch(authority, tool, args)
        assert result.get("blocked") and not result.get("approval_required"), (text, tool, result)
    inert.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["Run uptime in the shell.", "In the terminal, execute uptime."])
async def test_an_explicit_run_keeps_exactly_the_run_uptime_authority(inert, text):
    for allowed in (True, False):
        phrase = _execution_view(text, execution_allowed=allowed)
        baseline = _execution_view("run uptime", execution_allowed=allowed)
        assert phrase[:2] == baseline[:2]
        assert phrase[2].permits(ExactOperation.normalize("bash", "uptime")) is allowed
        assert not phrase[2].permits(ExactOperation.normalize("host_shell", "uptime"))
    authority = create_request_authority(text, owner="alice", session_id="run-d", execution_allowed=True)
    _, ran = await dispatch(authority, "bash", "uptime")
    assert ran.get("exit_code") == 0 and inert.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("admin,plan_mode,text,expect_execution", [
    (True, False, "Explain how to run uptime in the shell.", False),
    (True, False, "How do I use bash to check disk usage?", False),
    (True, False, "Describe how to delete a file using the terminal.", False),
    (True, False, "Run uptime in the shell.", True),
    (True, False, "In the terminal, execute uptime.", True),
    (False, False, "Run uptime in the shell.", False),
    (True, True, "Run uptime in the shell.", False),
])
async def test_the_chat_route_offers_execution_only_for_an_explicit_run(
        monkeypatch, admin, plan_mode, text, expect_execution):
    from tests.hv2_g07_route_harness import run_route
    obs = await run_route(
        monkeypatch, case_id="explain-route", message=text, session_model="gpt-4o",
        endpoint_url="http://127.0.0.1:9/v1", admin=admin, plan_mode=plan_mode)
    assert bool(_EXECUTION_TOOLS & set(obs.granted) - {"host_shell"}) is expect_execution, obs.granted
    assert bool(_EXECUTION_TOOLS & set(obs.offered) - {"host_shell"}) is expect_execution, obs.offered
    assert "host_shell" not in obs.granted
