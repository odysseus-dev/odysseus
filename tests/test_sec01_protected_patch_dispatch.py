"""Application-side protected workspace (SEC-01): Gate08 to broker patch path.

These tests run the real dispatcher (``execute_tool_block``), the real
producer (``prepare_patch``), the real application broker client and a real
``BrokerServer`` over an AF_UNIX packet pair. The broker runs in a thread of
this process; OS identity separation is qualified by the SEC-01 guest.
"""
import os
import socket
import threading

import pytest

from src.agent_runtime.authority import OperationGrant, RequestAuthority, bind_request_authority
from src.agent_runtime.effect_log import EffectLog
from src.agent_runtime.invocation import ExecutionInvocation, bind_invocation
from src.agent_runtime.journal import ActionJournal
from src.agent_runtime.resources import FilesystemRoot, NativeBackendResource
from src.tool_capabilities import ToolRunSecurityContext
from src.tool_execution import execute_tool_block
from src.tool_types import ToolBlock
from src.workspace_broker import runtime
from src.workspace_broker.authority import WorkspaceScope
from src.workspace_broker.client import WorkspaceBrokerClient
from src.workspace_broker.protocol import MAX_FRAME_BYTES
from src.workspace_broker.server import BrokerScope, BrokerServer
from src.workspace_broker.transactions import WorkspaceTransactions
from tests.approval_security_helpers import security_admin  # noqa: F401  (fixture)
from tests.test_canonical_execution_candidate import candidate  # noqa: F401  (fixture)

pytestmark = pytest.mark.skipif(not hasattr(socket, "SOCK_SEQPACKET"), reason="Linux packet transport")

PATCH = "*** Begin Patch\n*** Update File: target.txt\n@@\n-old\n+new\n*** End Patch"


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


def _start(workspace, state, effects, monkeypatch):
    for directory in (state, effects, state / "journal", state / "stage", state / "backup"):
        directory.mkdir(mode=0o700, exist_ok=True)
    workspace.chmod(0o700)
    monkeypatch.setattr("src.agent_runtime.effect_log.EFFECTS_DIR", str(effects))
    ids = {"expected_broker_uid": os.geteuid(), "expected_application_uid": os.geteuid() + 1}
    transactions = WorkspaceTransactions(workspace, state, **ids)
    app_end, broker_end = socket.socketpair(type=socket.SOCK_SEQPACKET)
    server = BrokerServer(connection=broker_end, transactions=transactions,
                          scope=BrokerScope("alice", None, "ws-1", "rev-1"), **ids)
    server.closed_by = None

    def serve():
        try:
            server.serve_forever()
        except Exception as error:  # the broker closes the channel on violations
            server.closed_by = error

    server.thread = threading.Thread(target=serve, daemon=True)
    server.thread.start()
    # The broker client is bound to the serving event loop, as at startup.
    client = WorkspaceBrokerClient(app_end, max_frame_bytes=MAX_FRAME_BYTES, timeout=5)
    mount = runtime.install_protected_workspace(runtime.ProtectedWorkspace(
        WorkspaceScope(os.path.normpath(str(workspace)), "ws-1", "alice", None), client, "rev-1", effects))
    return mount, server


def _stop(server):
    runtime._reset_for_tests()
    server.thread.join(timeout=5)


@pytest.fixture
async def protected(tmp_path, monkeypatch):
    workspace, effects = tmp_path / "workspace", tmp_path / "effects"
    workspace.mkdir()
    (workspace / "target.txt").write_bytes(b"old\n")
    mount, server = _start(workspace, tmp_path / "state", effects, monkeypatch)
    try:
        yield mount, workspace, effects, server
    finally:
        _stop(server)


def _authority(workspace, *tools):
    return RequestAuthority(
        "protected-request", "alice", "session-1", str(workspace),
        grants=tuple(OperationGrant(tool) for tool in tools),
        resource_roots=(FilesystemRoot.seal(workspace, owner="alice"),),
        backend_resources=tuple(NativeBackendResource(tool) for tool in tools),
        owned_scopes=(), launch_scopes=(), job_resources=(), browser_sessions=(), browser_pages=(),
    )


async def _run(workspace, tool, content, effects, *, security=None, authority=None):
    authority = authority or _authority(workspace, tool)
    journal = ActionJournal(workspace=str(workspace))
    journal.effects = EffectLog(journal.run_id, directory=effects)
    with bind_invocation(ExecutionInvocation(journal, authority)), bind_request_authority(authority):
        _, result = await execute_tool_block(
            ToolBlock(tool, content), workspace=str(workspace), owner="alice", session_id="session-1",
            request_authority=authority, security_context=security or ToolRunSecurityContext())
    return result, journal


async def test_protected_patch_commits_through_the_broker(protected):
    mount, workspace, effects, _ = protected
    result, journal = await _run(workspace, "apply_patch", PATCH, effects)
    assert result["exit_code"] == 0, result
    assert result["operation_settlement"] == "verified_commit"
    assert result["effect_uncertain"] is False
    assert (workspace / "target.txt").read_bytes() == b"new\n"
    assert journal.actions[0].operation_succeeded
    # The durable record pairs the pre-send reservation with its broker proof.
    reopened = EffectLog.load(journal.run_id, directory=effects)
    assert not reopened.pending_patches()
    assert mount.available


@pytest.mark.parametrize("root, target, allowed", [
    (None, "target.txt", False),
    ("src", "target.txt", False),
    ("src", "src-other/target.txt", False),
    ("src", "src/target.txt", True),
    ("..", "target.txt", True),  # an enclosing grant covers the whole workspace
])
async def test_patch_respects_narrowed_roots(protected, root, target, allowed):
    from dataclasses import replace

    _, workspace, effects, server = protected
    path = workspace / target
    path.parent.mkdir(exist_ok=True)
    path.write_text("old\n")
    roots = ()
    if root:
        (workspace / root).mkdir(exist_ok=True)
        roots = (FilesystemRoot.seal(workspace / root, owner="alice"),)
    authority = replace(_authority(workspace, "apply_patch"), resource_roots=roots)
    result, journal = await _run(workspace, "apply_patch", PATCH.replace("target.txt", target),
                                 effects, authority=authority)
    assert (result["exit_code"] == 0) is allowed
    assert path.read_text() == ("new\n" if allowed else "old\n")
    if not allowed:
        assert result["operation_settlement"] == "refused_before_entry"
        assert not server._seals
        assert not journal.effects.pending_patches()


async def test_stale_covering_root_refuses_but_unrelated_stale_root_does_not(protected):
    from dataclasses import replace

    _, workspace, effects, server = protected
    for name in ("src", "docs"):
        (workspace / name).mkdir()
        (workspace / name / "target.txt").write_text("old\n")
    src = FilesystemRoot.seal(workspace / "src", owner="alice")
    docs = FilesystemRoot.seal(workspace / "docs", owner="alice")
    # Replace docs with a different directory object: its sealed identity is stale.
    (workspace / "docs" / "target.txt").unlink()
    (workspace / "docs").rmdir()
    (workspace / "docs").mkdir()
    (workspace / "docs" / "target.txt").write_text("old\n")
    authority = replace(_authority(workspace, "apply_patch"), resource_roots=(src, docs))
    ok, _ = await _run(workspace, "apply_patch", PATCH.replace("target.txt", "src/target.txt"),
                       effects, authority=authority)
    assert ok["exit_code"] == 0, ok
    stale, journal = await _run(workspace, "apply_patch", PATCH.replace("target.txt", "docs/target.txt"),
                                effects, authority=authority)
    assert stale["operation_settlement"] == "refused_before_entry"
    assert (workspace / "docs" / "target.txt").read_text() == "old\n"
    assert not journal.effects.pending_patches()


async def test_symlinked_alias_resolves_to_the_mount(protected, tmp_path):
    mount, workspace, _, _ = protected
    alias = tmp_path / "alias"
    alias.symlink_to(workspace, target_is_directory=True)
    assert runtime.protected_workspace(str(alias)) is mount
    assert runtime.protected_workspace(str(workspace) + "/") is mount


async def test_mount_requires_a_canonical_workspace_path(tmp_path, monkeypatch):
    monkeypatch.setattr("src.agent_runtime.effect_log.EFFECTS_DIR", str(tmp_path))
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real, target_is_directory=True)
    a, b = socket.socketpair(type=socket.SOCK_SEQPACKET)
    client = WorkspaceBrokerClient(a, max_frame_bytes=MAX_FRAME_BYTES, timeout=1)
    try:
        with pytest.raises(ValueError, match="canonical"):
            runtime.install_protected_workspace(runtime.ProtectedWorkspace(
                WorkspaceScope(str(tmp_path / "link"), "ws", "alice", None), client, "rev", tmp_path))
        assert not runtime.protected_mode()
    finally:
        client.close()
        b.close()


async def test_stale_patch_is_refused_without_mutation(protected):
    _, workspace, effects, _ = protected
    stale = PATCH.replace("-old", "-other")
    result, journal = await _run(workspace, "apply_patch", stale, effects)
    assert result["exit_code"] == 1
    assert (workspace / "target.txt").read_bytes() == b"old\n"
    assert not journal.actions[0].operation_succeeded


async def test_broker_revision_revocation_closes_the_channel_fail_closed(protected):
    from src.workspace_broker.protocol import ProtocolError, RevisionBarrier

    mount, workspace, effects, server = protected
    # A supervisor-side revocation reaches only the broker. The application's
    # stale revision is then a scope violation and the broker drops the channel.
    server.dispatch(RevisionBarrier("revoke", "rev-2"))
    result, journal = await _run(workspace, "apply_patch", PATCH, effects)
    assert result["exit_code"] == 1
    assert result["failure_kind"] == "broker_unavailable"
    assert (workspace / "target.txt").read_bytes() == b"old\n"
    assert not journal.actions[0].operation_succeeded
    assert not mount.available
    server.thread.join(timeout=5)
    assert isinstance(server.closed_by, ProtocolError)


@pytest.mark.parametrize("tool,content", [
    ("write_file", '{"path": "target.txt", "content": "pwned"}'),
    ("edit_file", '{"path": "target.txt", "old_string": "old", "new_string": "pwned"}'),
    ("host_shell", '{"command": "echo pwned > target.txt"}'),
    ("manage_bg_jobs", '{"action": "start", "command": "echo pwned > target.txt"}'),
])
async def test_unmediated_workspace_tools_fail_closed(protected, tool, content):
    _, workspace, effects, _ = protected
    result, _ = await _run(workspace, tool, content, effects)
    assert result["blocked"] is True
    assert result["failure_kind"] == "protected_workspace_unmediated"
    assert (workspace / "target.txt").read_bytes() == b"old\n"


async def test_unknown_send_outcome_poisons_the_channel(protected, monkeypatch):
    from src.workspace_broker.client import BrokerOutcomeUnknown

    mount, workspace, effects, _ = protected

    async def lost(_admission):
        raise BrokerOutcomeUnknown("synthetic loss after send")

    monkeypatch.setattr(mount.client, "submit_patch", lost)
    result, journal = await _run(workspace, "apply_patch", PATCH, effects)
    assert result["exit_code"] == 1
    assert result["effect_uncertain"] is True
    assert not journal.actions[0].operation_succeeded
    # The reservation stays pending for status recovery; it is never resubmitted.
    assert len(EffectLog.load(journal.run_id, directory=effects).pending_patches()) == 1
    assert not mount.available
    again, _ = await _run(workspace, "apply_patch", PATCH, effects)
    assert again["failure_kind"] == "broker_unavailable"
    assert again["operation_settlement"] == "refused_before_entry"


@pytest.mark.parametrize("stale", [False, True])
async def test_external_context_gate_offers_an_exact_card_and_the_approval_commits(protected, stale):
    from hashlib import sha256
    from src.tool_approvals import tool_approval_store
    from src.workspace_broker.authority import exact_patch_text, parse_patch

    mount, workspace, effects, server = protected
    security = ToolRunSecurityContext(external_untrusted_context_seen=True, external_sources=["web_search"])
    authority = _authority(workspace, "apply_patch")
    result, _ = await _run(workspace, "apply_patch", PATCH, effects, security=security, authority=authority)
    assert result["blocked"] is True and result["approval_required"] is True
    card = result["ask_user"]
    assert card["action"]["tool"] == "apply_patch"
    pinned = card["action"]["content"]
    assert parse_patch(exact_patch_text(pinned))[0]["expected_sha256"] == sha256(b"old\n").hexdigest()
    assert (workspace / "target.txt").read_bytes() == b"old\n" and not server._seals

    # The approval continues the exact patch; the broker seals and binds it.
    approval = tool_approval_store.consume(card["approval_id"], decision="approve_task", owner="alice",
                                           session_id="session-1")
    assert approval is not None
    journal = ActionJournal(workspace=str(workspace))
    journal.effects = EffectLog(journal.run_id, directory=effects)
    if stale:
        (workspace / "target.txt").write_bytes(b"old\nchanged after review\n")
    with bind_invocation(ExecutionInvocation(journal, authority)), bind_request_authority(authority):
        _, result = await execute_tool_block(
            ToolBlock("apply_patch", pinned), workspace=str(workspace), owner="alice", session_id="session-1",
            request_authority=authority, security_context=security, exact_approval=approval)
    if stale:
        assert result["failure_kind"] == "patch_refused", result
        assert (workspace / "target.txt").read_bytes() == b"old\nchanged after review\n"
        assert not journal.effects.pending_patches()
        return
    assert result["operation_settlement"] == "verified_commit", result
    assert (workspace / "target.txt").read_bytes() == b"new\n"

    # Single use: the same approval cannot run the patch again.
    (workspace / "target.txt").write_bytes(b"old\n")
    journal = ActionJournal(workspace=str(workspace))
    journal.effects = EffectLog(journal.run_id, directory=effects)
    with bind_invocation(ExecutionInvocation(journal, authority)), bind_request_authority(authority):
        _, again = await execute_tool_block(
            ToolBlock("apply_patch", pinned), workspace=str(workspace), owner="alice", session_id="session-1",
            request_authority=authority, security_context=security, exact_approval=approval)
    assert again.get("exit_code") != 0 and (workspace / "target.txt").read_bytes() == b"old\n"


@pytest.mark.parametrize("content", [b"old\r\n", b"old\x00\n"])
async def test_patch_update_refuses_unsupported_existing_bytes(protected, content):
    _, workspace, effects, _ = protected
    (workspace / "target.txt").write_bytes(content)
    result, journal = await _run(workspace, "apply_patch", PATCH, effects)
    assert result["failure_kind"] == "patch_refused"
    assert not journal.actions[0].operation_succeeded
    assert (workspace / "target.txt").read_bytes() == content


async def test_other_workspaces_are_unaffected(protected, tmp_path):
    _, _, effects, _ = protected
    assert runtime.protected_workspace(str(tmp_path / "elsewhere")) is None
    assert runtime.protected_workspace(None) is None


async def test_mount_cannot_be_replaced(protected):
    mount = protected[0]
    with pytest.raises(RuntimeError, match="already installed"):
        runtime.install_protected_workspace(mount)


async def test_mount_requires_the_runtime_effect_store(tmp_path):
    a, b = socket.socketpair(type=socket.SOCK_SEQPACKET)
    client = WorkspaceBrokerClient(a, max_frame_bytes=MAX_FRAME_BYTES, timeout=1)
    try:
        with pytest.raises(ValueError, match="effect store"):
            runtime.install_protected_workspace(runtime.ProtectedWorkspace(
                WorkspaceScope(str(tmp_path), "ws", "alice", None), client, "rev", tmp_path / "other"))
        assert not runtime.protected_mode()
    finally:
        client.close()
        b.close()


@pytest.mark.parametrize("entry", ["main", "wrapped"])
async def test_canonical_turn_patches_a_protected_workspace(monkeypatch, security_admin, tmp_path, entry):
    from dataclasses import replace
    import json
    from src.agent_runtime.authority import create_request_authority
    from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
    from src.turn_contract import resolve_full_inventory_contract
    from tests.test_canonical_execution_candidate import call, frames, request, run, script

    target = security_admin / "target.txt"
    target.write_bytes(b"old\n")
    _, server = _start(security_admin, tmp_path / "state", tmp_path / "effects", monkeypatch)
    try:
        options = request(security_admin, entry)
        text = "Fix target.txt in my workspace: replace old with new."
        options["messages"] = [{"role": "user", "content": text}]
        options["request_authority"] = create_request_authority(
            text, owner="alice", session_id=options["session_id"], workspace=options["workspace"],
            client_runtime_context=options["client_runtime_context"], execution_allowed=True)
        schemas = [s for s in FUNCTION_TOOL_SCHEMAS if s["function"]["name"] in {"apply_patch", "write_file", "bash"}]
        contract = resolve_full_inventory_contract(schemas=schemas, policy=options["tool_policy"])
        options["turn_contract"] = replace(contract, selection_mode=options["turn_contract"].selection_mode)
        requests = script(monkeypatch, [
            frames(call("patch-1", "apply_patch", {"patch_text": PATCH})),
            frames(answer="Done."),
        ])
        _, events = await run(options, entry)
    finally:
        _stop(server)
    offered = {t["function"]["name"] for t in (requests[0][0].get("tools") or ())}
    assert "apply_patch" in offered
    # Writers other than the broker patch stay off; bash runs over a disposable view.
    assert "write_file" not in offered and "bash" in offered
    outputs = [e for e in events if e.get("type") == "tool_output" and e.get("tool") == "apply_patch"]
    assert outputs and outputs[0]["operation_settlement"] == "verified_commit", outputs
    assert target.read_bytes() == b"new\n"
    assert json.dumps(events).count("verified_commit") >= 1


def _launch(tmp_path):
    from src.workspace_broker.delivery import Principal

    control, peer = socket.socketpair(type=socket.SOCK_SEQPACKET)
    peer.close()
    return runtime.ProtectedLaunch(control, 2000, 2001, Principal(1, 0, 0),
                                   WorkspaceScope(str(tmp_path), "ws", "alice", None), "rev"), control


async def test_unconfigured_lifespan_installs_nothing():
    runtime._reset_for_tests()
    assert await runtime.open_configured_workspace(None) is None
    assert not runtime.protected_mode()


async def test_configured_launch_without_owned_domain_refuses_startup(tmp_path):
    runtime._reset_for_tests()
    launch, control = _launch(tmp_path)
    runtime.configure_protected_workspace(launch)
    with pytest.raises(RuntimeError):
        runtime.configure_protected_workspace(launch)
    with pytest.raises(RuntimeError, match="owned Harness V2 persistence domain"):
        await runtime.open_configured_workspace(None)
    assert control.fileno() == -1  # the launcher channel never outlives startup
    assert not runtime.protected_mode()
    # The launch was consumed; a later lifespan cannot pick it up.
    assert await runtime.open_configured_workspace(None) is None


async def test_configured_launch_reconciles_the_owned_effect_store(tmp_path, monkeypatch):
    runtime._reset_for_tests()
    launch, control = _launch(tmp_path)
    seen = {}

    class Ownership:
        path = tmp_path / "effects" / "domain.lock"

        def check(self):
            seen["checked"] = True

    async def start(control_arg, **kwargs):
        seen.update(kwargs, control=control_arg)
        return "mounted"

    monkeypatch.setattr(runtime, "start_protected_workspace", start)
    runtime.configure_protected_workspace(launch)
    assert await runtime.open_configured_workspace(Ownership()) == "mounted"
    assert seen["checked"] and seen["control"] is control
    assert seen["effects_dir"] == tmp_path / "effects"
    assert (seen["expected_uid"], seen["peer_uid"], seen["policy_revision"]) == (2000, 2001, "rev")
    assert control.fileno() == -1
