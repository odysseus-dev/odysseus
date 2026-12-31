"""OD-1: real dispatch under active authority, with real native process effects."""
from dataclasses import replace
import asyncio

import pytest

from src.agent_runtime.authority import (
    MISSING_AUTHORITY, ExactOperation, OperationGrant, RequestAuthority,
    active_request_authority, bind_request_authority, with_request_authority,
)
from src.tool_approvals import ToolApprovalStore
from src.tool_capabilities import ToolRunSecurityContext, capabilities_for_action
from src.tool_policy import ToolPolicy
from src.tool_types import ToolBlock
from tests.test_runtime_resource_integration import workspace  # noqa: F401
from tests.test_browser_resource_identity import producer, observed  # noqa: F401


def root(workspace):
    return RequestAuthority("od-1", "alice", "thread", str(workspace),
                            (OperationGrant("get_workspace"),))


@pytest.fixture(autouse=True)
def _external_context_gate_enabled(monkeypatch):
    """Keep dev's prompt-injection gate assertions under safeguard-on mode."""
    import src.settings as settings_mod
    orig_get_setting = settings_mod.get_setting
    monkeypatch.setattr(
        settings_mod,
        "get_setting",
        lambda key, default=None: True if key == "external_untrusted_context_gate" else orig_get_setting(key, default),
    )


def proposal(authority, tool, content):
    store = ToolApprovalStore()
    pending = store.create(owner=authority.owner, session_id=authority.session_id,
        origin_run_id="od-1-run", tool_name=tool, content=content,
        workspace=authority.workspace, request_authority=authority,
        external_untrusted_context_seen=True, capabilities=capabilities_for_action(tool, content))
    return store, pending


def approve(authority, tool, content):
    store, pending = proposal(authority, tool, content)
    exact = store.consume(pending.approval_id, decision="approve", owner=authority.owner,
                          session_id=authority.session_id, allow_continuation=False)
    assert exact is not None and not exact.allow_remaining_actions
    assert store.consume(pending.approval_id, decision="approve", owner=authority.owner,
                         session_id=authority.session_id, allow_continuation=False) is None
    return exact


async def dispatch(authority, tool, content, exact=None, *, explicit=MISSING_AUTHORITY, **kwargs):
    from src import tool_execution
    return await tool_execution.execute_tool_block(ToolBlock(tool, content),
        owner=authority.owner, session_id=authority.session_id, workspace=authority.workspace,
        request_authority=explicit, exact_approval=exact,
        security_context=ToolRunSecurityContext(external_untrusted_context_seen=True), **kwargs)


def command(tool, filename="effect"):
    if tool == "bash":
        return f"printf x >> {filename}"
    return f"with open('{filename}', 'a') as effect:\n    effect.write('x')"


@pytest.mark.parametrize("tool", ["bash", "python"])
@pytest.mark.parametrize("binding", ["implicit", "same", "copy", "policy_copy", "decorated"])
@pytest.mark.parametrize("policy_change", [False, True])
async def test_ungranted_exact_action_executes_once_under_active_parent(workspace, tool, binding, policy_change):
    authority = root(workspace)
    content = command(tool)
    exact = approve(authority, tool, content)
    assert exact.pending.process_operation.launch is not None
    assert not authority.permits(ExactOperation.normalize(tool, content))
    before = authority.to_dict()
    dispatch_options = {"disabled_tools": {"python" if tool == "bash" else "bash"}} if policy_change else {}

    @with_request_authority
    async def resumed(messages, request_authority=MISSING_AUTHORITY, exact_approval=None, disabled_tools=()):
        yield await dispatch(authority, tool, content, exact_approval, explicit=request_authority,
                             disabled_tools=disabled_tools)

    with bind_request_authority(authority):
        if binding == "decorated":
            rows = [row async for row in resumed([], exact_approval=exact, **dispatch_options)]
            _, first = rows[0]
        else:
            explicit = {"implicit": MISSING_AUTHORITY, "same": authority,
                        "copy": replace(authority),
                        "policy_copy": authority.restrict(disabled_tools={"python" if tool == "bash" else "bash"})}[binding]
            _, first = await dispatch(authority, tool, content, exact, explicit=explicit, **dispatch_options)
        # On the baseline the claim succeeds, then producer admission fails.
        assert first.get("exit_code") == 0, (exact._claimed, first)
        assert exact._claimed
        assert (workspace / "effect").read_text() == "x"
        _, replay = await dispatch(authority, tool, content, exact)
        assert replay.get("blocked") is True, replay
        _, sibling = await dispatch(authority, tool, command(tool, "sibling"))
        assert sibling.get("blocked") is True, sibling
        assert not (workspace / "sibling").exists()
        assert (workspace / "effect").read_text() == "x"
        assert active_request_authority() is authority
    assert active_request_authority() is None
    assert authority.to_dict() == before


@pytest.mark.parametrize("tool", ["bash", "python"])
async def test_concurrent_dispatch_cannot_replay_one_exact_claim(workspace, tool):
    authority = root(workspace)
    content = command(tool)
    exact = approve(authority, tool, content)
    with bind_request_authority(authority):
        rows = await asyncio.gather(dispatch(authority, tool, content, exact),
                                    dispatch(authority, tool, content, exact))
        assert active_request_authority() is authority
    assert sum(result.get("exit_code") == 0 for _, result in rows) == 1, rows
    assert sum(result.get("blocked") is True for _, result in rows) == 1, rows
    assert exact._claimed and (workspace / "effect").read_text() == "x"


@pytest.mark.parametrize("resume", ["origin", "intersection", "continuation", "narrowed"])
async def test_rootless_approval_resume_preserves_child_provenance(workspace, resume):
    authority = root(workspace)
    content = command("bash")
    exact = approve(authority, "bash", content)
    if resume == "intersection":
        supplied = authority.intersect(replace(authority))
    elif resume == "continuation":
        supplied = authority.continuation(owner="alice", session_id="thread")
    elif resume == "narrowed":
        supplied = authority.intersect(replace(authority, resource_roots=(), launch_scopes=()))
    else:
        supplied = MISSING_AUTHORITY

    @with_request_authority
    async def resumed(messages, request_authority=MISSING_AUTHORITY, exact_approval=None):
        yield await dispatch(authority, "bash", content, exact_approval, explicit=request_authority)

    assert active_request_authority() is None
    rows = [row async for row in resumed([], request_authority=supplied, exact_approval=exact)]
    _, result = rows[0]
    if resume == "origin":
        assert result.get("exit_code") == 0, result
        assert exact._claimed and (workspace / "effect").read_text() == "x"
    else:
        assert result.get("blocked") is True, result
        assert not exact._claimed and not (workspace / "effect").exists()
        assert supplied.inherited
    assert active_request_authority() is None


@pytest.mark.parametrize("restriction", ["denied", "block_all", "disable_mcp"])
def test_rebinding_cannot_remove_parent_policy(workspace, restriction):
    authority = root(workspace)
    values = {"denied": frozenset({"bash"})} if restriction == "denied" else {restriction: True}
    parent = replace(authority, **values)
    with bind_request_authority(parent):
        with bind_request_authority(authority) as effective:
            assert getattr(effective, restriction) == getattr(parent, restriction)
            assert effective.inherited
        assert active_request_authority() is parent


async def test_external_context_gate_still_blocks_granted_process_without_approval(workspace):
    from src.tool_capabilities import TOOL_APPROVAL_GATE_ENABLED
    assert TOOL_APPROVAL_GATE_ENABLED
    authority = RequestAuthority("od-1", "alice", "thread", str(workspace), (OperationGrant("bash"),))
    with bind_request_authority(authority):
        _, result = await dispatch(authority, "bash", command("bash"))
    assert result.get("blocked") is True, result
    assert not (workspace / "effect").exists()


@pytest.mark.parametrize("tool", ["bash", "python"])
@pytest.mark.parametrize("change", ["content", "path", "owner", "session", "workspace", "request"])
async def test_changed_approval_binding_never_executes(workspace, tool, change):
    authority = root(workspace)
    content = command(tool)
    exact = approve(authority, tool, content)
    if change in {"content", "path"}:
        content = content + "\n# changed" if change == "content" else command(tool, "changed")
    else:
        fields = {"owner": "owner", "session": "session_id", "workspace": "workspace",
                  "request": "request_id"}
        value = "bob" if change == "owner" else "other"
        authority = replace(authority, **{fields[change]: value}, resource_roots=(), launch_scopes=())
    with bind_request_authority(authority):
        _, result = await dispatch(authority, tool, content, exact)
    assert result.get("blocked") is True, result
    assert not exact._claimed
    assert list(workspace.iterdir()) == []


@pytest.mark.parametrize("child_kind", ["intersection", "continuation", "grant", "root", "backend", "launch"])
async def test_root_approval_cannot_widen_a_genuine_child(workspace, child_kind):
    authority = root(workspace)
    content = command("bash")
    exact = approve(authority, "bash", content)
    if child_kind == "intersection":
        child = authority.intersect(replace(authority))
    elif child_kind == "continuation":
        child = authority.continuation(owner="alice", session_id="thread")
    else:
        field = {"grant": "grants", "root": "resource_roots", "backend": "backend_resources",
                 "launch": "launch_scopes"}[child_kind]
        # Use a granted parent to ensure a real narrowing, including launch.
        authority = RequestAuthority("od-1", "alice", "thread", str(workspace),
                                     (OperationGrant("bash"),))
        exact = approve(authority, "bash", content)
        # A launch scope carries its own root/backend. Remove that capability
        # too when narrowing those resources, rather than retaining a launch
        # that independently grants the same root/backend.
        narrowing = {field: ()}
        if child_kind in {"root", "backend"}:
            narrowing["launch_scopes"] = ()
        child = authority.intersect(replace(authority, **narrowing))
    assert child.inherited
    with bind_request_authority(authority):
        _, result = await dispatch(child, "bash", content, exact, explicit=child)
    assert result.get("blocked") is True, result
    assert not exact._claimed
    assert not (workspace / "effect").exists()


@pytest.mark.parametrize("mode", ["disabled", "block_all", "unarmed", "delegated", "denied"])
async def test_policy_and_approval_gate_still_precede_effects(workspace, mode):
    from src import tool_execution
    authority = root(workspace)
    content = command("bash")
    exact = approve(authority, "bash", content)
    policy = ToolPolicy(block_all_tool_calls=True) if mode == "block_all" else None
    if mode == "denied":
        store, pending = proposal(authority, "bash", content)
        exact = store.consume(pending.approval_id, decision="deny", owner="alice", session_id="thread")
        assert exact is None
    context = ToolRunSecurityContext(external_untrusted_context_seen=mode != "unarmed",
                                     delegated_credential=mode == "delegated")
    with bind_request_authority(authority):
        _, result = await tool_execution.execute_tool_block(ToolBlock("bash", content),
            owner="alice", session_id="thread", workspace=str(workspace),
            security_context=context, exact_approval=exact, tool_policy=policy,
            disabled_tools={"bash"} if mode == "disabled" else ())
    assert result.get("blocked") is True, result
    assert exact is None or not exact._claimed
    assert not (workspace / "effect").exists()


@pytest.mark.parametrize("replacement", ["root", "symlink"])
async def test_replaced_workspace_identity_denied_before_claim(workspace, replacement):
    authority = root(workspace)
    exact = approve(authority, "bash", command("bash"))
    retired = workspace.with_name("retired")
    workspace.rename(retired)
    if replacement == "root":
        workspace.mkdir()
    else:
        workspace.symlink_to(retired, target_is_directory=True)
    with bind_request_authority(authority):
        _, result = await dispatch(authority, "bash", command("bash"), exact)
    assert result.get("failure_kind") in {"resource_identity_denied", "request_authority_denied"}, result
    assert not exact._claimed
    assert not (workspace / "effect").exists() and not (retired / "effect").exists()


def browser_root(workspace):
    # Resource observation and operation admission are separate. Retain the
    # server-observed session, but no operation grant for private_browser.
    observed_authority = RequestAuthority("od-1", "alice", "thread", str(workspace),
                                          (OperationGrant("private_browser"),))
    return replace(observed_authority, grants=(OperationGrant("get_workspace"),))


@pytest.mark.parametrize("policy_change", [False, True])
async def test_ungranted_browser_metadata_exact_approval_under_active_parent(workspace, producer, policy_change):
    await observed(producer)
    authority = browser_root(workspace)
    content = '{"action":"session_info"}'
    exact = approve(authority, "private_browser", content)
    assert exact.pending.browser_operation is not None
    before = authority.to_dict()
    with bind_request_authority(authority):
        _, first = await dispatch(authority, "private_browser", content, exact,
                                  disabled_tools={"bash"} if policy_change else ())
        assert first.get("exit_code") == 0, (exact._claimed, first)
        assert first.get("executed") is True
        producer.calls.clear()
        producer.cdp_calls.clear()
        _, replay = await dispatch(authority, "private_browser", content, exact)
        assert replay.get("blocked") is True, replay
        assert producer.calls == producer.cdp_calls == []
    assert exact._claimed and authority.to_dict() == before


@pytest.mark.parametrize("change", ["owner", "session", "request", "browser", "child"])
async def test_browser_exact_approval_identity_and_child_restrictions(workspace, producer, change):
    from src import browser_identity as browser
    record = await observed(producer)
    authority = browser_root(workspace)
    content = '{"action":"session_info"}'
    exact = approve(authority, "private_browser", content)
    if change == "browser":
        producer.guid = "87654321-1234-1234-1234-123456789abc"
        await browser.observe_registered(record)
    elif change == "child":
        authority = authority.intersect(replace(authority, browser_sessions=(), browser_pages=()))
    else:
        field = {"owner": "owner", "session": "session_id", "request": "request_id"}[change]
        authority = replace(authority, **{field: "other"}, resource_roots=(),
                            browser_sessions=(), browser_pages=())
    producer.calls.clear()
    producer.cdp_calls.clear()
    with bind_request_authority(authority):
        _, result = await dispatch(authority, "private_browser", content, exact)
    assert result.get("exit_code") == 1, result
    assert not exact._claimed
    assert producer.calls == producer.cdp_calls == []
