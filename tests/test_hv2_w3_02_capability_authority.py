"""Bounded local capability identity and ordinary Gate08 producer evidence."""
import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest

from backend.agent.approval_flow import propose_exact_operation
from backend.agent.capabilities import filter_schemas
from core import database
from src import tool_execution
from src import tool_capabilities as catalog
from src.agent_runtime.authority import ExactOperation, OperationGrant, RequestAuthority
from src.agent_runtime.project_authority import (
    add_project_member, bind_session_project, create_project, revoke_project_member,
)
from src.agent_runtime.remote_resources import BoundBackendOperation
from src.agent_runtime.resource_arbitration import ArbitrationLimits, CleanupReceipt, FixedResourceArbiter, LeaseOwner
from src.agent_tools import TOOL_HANDLERS
from src.mcp_manager import McpManager
from src.tool_approvals import tool_approval_store
from src.tool_capabilities import ToolEffect, ToolRunSecurityContext, capabilities_for_action
from src.tool_policy import build_effective_tool_policy
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS, function_call_to_tool_block
from src.tool_security import plan_mode_disabled_tools
from src.tool_types import ToolBlock

TOOL = "get_workspace"


@pytest.fixture
def scoped_authority(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "false")
    owner = "alice"
    session = uuid4().hex
    project = uuid4().hex
    with database.SessionLocal() as db:
        db.add(database.Session(id=session, owner=owner, name="pilot", model="fixture",
                               endpoint_url="http://unused.invalid"))
        db.flush()
        raw = db.connection().connection.driver_connection
        create_project(raw, project, "project-owner", "pilot project")
        add_project_member(raw, project, owner)
        bind_session_project(raw, session, project, "project-owner")
        db.commit()
    return RequestAuthority("pilot-request", owner, session, str(tmp_path),
                            approvable=frozenset({TOOL}), project_id=project)


@pytest.fixture
def starts(monkeypatch):
    calls = []
    real = TOOL_HANDLERS[TOOL]

    async def counted(content, context):
        calls.append((content, context["owner"], context["request_authority"].project_id))
        return await real(content, context)

    monkeypatch.setitem(TOOL_HANDLERS, TOOL, counted)
    return calls


def approve(authority):
    security = ToolRunSecurityContext()
    card = propose_exact_operation(
        operation=ExactOperation.normalize(TOOL, "{ }"),
        authority=authority, security=security, workspace=authority.workspace,
    )
    approval = tool_approval_store.consume(card["approval_id"], decision="approve",
        owner=authority.owner, session_id=authority.session_id)
    assert approval is not None and not approval.allow_remaining_actions
    assert approval.pending.origin_run_id == security.run_id
    return approval


async def dispatch(authority, *, tool=TOOL, content="{}", approval=None, **kwargs):
    _, result = await tool_execution.execute_tool_block(
        ToolBlock(tool, content), owner=authority.owner, session_id=authority.session_id,
        workspace=authority.workspace, request_authority=authority,
        security_context=ToolRunSecurityContext(), exact_approval=approval, **kwargs,
    )
    return result


def test_revision_uses_only_material_contract():
    capability = catalog.qualified_native_capability(TOOL)
    assert capability.identity == ("native", "odysseus", TOOL)
    assert len(capability.material_revision) == 64
    assert replace(capability, argument_schema_json=(
        '{"additionalProperties":false,"properties":{},"type":"object"}'
    )).material_revision == capability.material_revision
    assert replace(capability, policy_epoch=9).material_revision == capability.material_revision
    for change in (
        {"argument_schema_json": '{"type":"object","additionalProperties":true}'},
        {"adapter": "changed.handler"}, {"execution_version": 2},
        {"normalization": "changed"}, {"scope": "changed"},
        {"effects": frozenset({ToolEffect.WRITE_WORKSPACE})},
        {"guarantees": "changed"},
    ):
        updated = replace(capability, **change)
        assert updated.identity == capability.identity
        assert updated.material_revision != capability.material_revision


async def test_exact_store_canonicalizes_legacy_dispatch_spelling(scoped_authority, starts):
    pending = tool_approval_store.create(
        owner=scoped_authority.owner, session_id=scoped_authority.session_id,
        origin_run_id="alias-origin", tool_name=f" {TOOL} ", content="",
        workspace=scoped_authority.workspace, external_untrusted_context_seen=False,
        capabilities=capabilities_for_action(TOOL, ""),
        request_authority=scoped_authority, exact_only=True,
    )
    assert pending.tool_name == TOOL and pending.content == "{}" and pending.qualified_binding
    approval = tool_approval_store.consume(pending.approval_id, decision="approve",
        owner=scoped_authority.owner, session_id=scoped_authority.session_id)
    legacy = replace(approval, pending=replace(pending, qualified_binding=None))
    assert (await dispatch(scoped_authority, tool=f" {TOOL} ", content="", approval=legacy))["blocked"]
    assert starts == []
    assert (await dispatch(scoped_authority, tool=f" {TOOL} ", content="", approval=approval))["exit_code"] == 0
    assert starts == [("{}", scoped_authority.owner, scoped_authority.project_id)]


async def test_real_gate08_approval_and_presentation_only_edit(scoped_authority, starts, monkeypatch):
    authority = scoped_authority
    schema = next(s["function"] for s in FUNCTION_TOOL_SCHEMAS if s["function"]["name"] == TOOL)
    capability = catalog.qualified_native_capability(TOOL)
    assert schema["parameters"] == capability.argument_schema
    assert (await dispatch(authority))["blocked"]
    assert starts == []

    approval = approve(authority)
    binding = json.loads(approval.pending.qualified_binding)
    assert binding["capability_id"] == list(capability.identity)
    assert binding["material_revision"] == capability.material_revision
    assert binding["scope"]["project_id"] == authority.project_id
    assert binding["scope"]["owner"] == authority.owner
    assert binding["scope"]["workspace"] == authority.workspace
    assert binding["scope"]["session_id"] == authority.session_id
    assert binding["scope"]["session_incarnation"]
    assert binding["scope"]["project_revision"] > 0

    monkeypatch.setitem(schema, "description", "Updated display copy")
    block = function_call_to_tool_block(TOOL, " { } ")
    assert block.content == "{}"
    result = await dispatch(authority, content=block.content, approval=approval)
    assert result["exit_code"] == 0 and result["output"].startswith("/workspace")
    assert starts == [("{}", authority.owner, authority.project_id)]
    assert (await dispatch(authority, approval=approval))["blocked"]
    assert tool_approval_store.consume(approval.pending.approval_id, decision="approve",
        owner=authority.owner, session_id=authority.session_id) is None
    assert len(starts) == 1


@pytest.mark.parametrize("content", ["[]", "0", "null", "false", '{"path":"ignored"}',
                                    '{"x":1,"x":2}', "{", " " * 4097, "[" * 1900])
async def test_invalid_native_and_legacy_arguments_never_start(scoped_authority, starts, content):
    assert function_call_to_tool_block(TOOL, content) is None
    authority = replace(scoped_authority, grants=(OperationGrant(TOOL),))
    assert (await dispatch(authority, content=content))["blocked"]
    assert starts == []


@pytest.mark.parametrize("drift", ["schema", "adapter", "epoch", "membership", "incarnation",
                                   "project", "project_binding", "project_revision", "owner",
                                   "workspace", "request", "expiry", "legacy"])
async def test_stale_or_wrong_scope_approval_never_starts(scoped_authority, starts, monkeypatch, drift):
    authority = scoped_authority
    approval = approve(authority)
    declaration = catalog.qualified_native_capability(TOOL)
    if drift == "schema":
        monkeypatch.setattr(catalog, "_WORKSPACE_CAPABILITY", replace(declaration,
            argument_schema_json='{"type":"object","additionalProperties":true}'))
    elif drift == "adapter":
        monkeypatch.setattr(catalog, "_WORKSPACE_CAPABILITY", replace(declaration, execution_version=2))
    elif drift == "epoch":
        monkeypatch.setattr(catalog, "_WORKSPACE_CAPABILITY", replace(declaration, policy_epoch=2))
    elif drift in {"membership", "incarnation", "project_binding", "project_revision"}:
        with database.engine.begin() as connection:
            raw = connection.connection.driver_connection
            if drift == "membership":
                revoke_project_member(raw, authority.project_id, authority.owner)
            elif drift == "project_revision":
                add_project_member(raw, authority.project_id, authority.owner, "reviewer")
            elif drift == "project_binding":
                new_project = uuid4().hex
                create_project(raw, new_project, "project-owner", "replacement")
                add_project_member(raw, new_project, authority.owner)
                raw.execute("DELETE FROM session_projects WHERE session_id=?", (authority.session_id,))
                bind_session_project(raw, authority.session_id, new_project, "project-owner")
            else:
                connection.exec_driver_sql("UPDATE sessions SET incarnation=? WHERE id=?",
                                           (uuid4().hex, authority.session_id))
    elif drift == "project":
        authority = replace(authority, project_id=None)
    elif drift == "owner":
        authority = replace(authority, owner="mallory", resource_roots=())
    elif drift == "workspace":
        authority = replace(authority, workspace="")
    elif drift == "request":
        authority = replace(authority, request_id="another-request")
    elif drift == "expiry":
        monkeypatch.setattr("src.tool_approvals.time.time", lambda: approval.pending.expires_at)
    elif drift == "legacy":
        approval = replace(approval, pending=replace(approval.pending, qualified_binding=None))

    result = await dispatch(authority, approval=approval)
    assert result.get("blocked"), result
    assert starts == []
    assert not approval._claimed


async def test_currentness_rechecked_after_initial_match(scoped_authority, starts, monkeypatch):
    approval = approve(scoped_authority)
    declaration = catalog.qualified_native_capability(TOOL)
    real_validate = BoundBackendOperation.validate

    def validate_then_change_revision(backend, context=None):
        real_validate(backend, context)
        monkeypatch.setattr(catalog, "_WORKSPACE_CAPABILITY", replace(declaration, execution_version=2))

    monkeypatch.setattr(BoundBackendOperation, "validate", validate_then_change_revision)
    result = await dispatch(scoped_authority, approval=approval)
    assert result.get("policy") == "exact_tool_approval", result
    assert not approval._claimed and starts == []


@pytest.mark.parametrize("revoke", [False, True], ids=["current", "revoked"])
async def test_gate08_rechecks_project_after_fixture_admission_wait(scoped_authority, starts, revoke):
    authority = scoped_authority
    approval = approve(authority)
    arbiter = FixedResourceArbiter({"fixture": (("workspace", "write"),)},
                                   limits=ArbitrationLimits(1, 1, 1, 1))
    blocker = asyncio.create_task(arbiter.acquire("fixture", LeaseOwner("blocker", 1, "hold")))
    hold = await blocker
    issued = asyncio.Event()

    async def dispatch_after_wait():
        issued.set()
        lease = await arbiter.acquire("fixture", LeaseOwner("request", 1, "read"))
        return lease, await dispatch(authority, approval=approval)

    queued = asyncio.create_task(dispatch_after_wait())
    try:
        async with asyncio.timeout(5):
            await issued.wait()
            assert arbiter.pending_count == 1 and starts == []
            if revoke:
                with database.engine.begin() as connection:
                    raw = connection.connection.driver_connection
                    revoke_project_member(raw, authority.project_id, authority.owner)
            assert arbiter.settle(hold, CleanupReceipt(hold, hold.owner, blocker, "CLEAN"))
            lease, result = await queued
    finally:
        if not queued.done():
            queued.cancel()
            await asyncio.gather(queued, return_exceptions=True)
    assert arbiter.settle(lease, CleanupReceipt(lease, lease.owner, queued, "CLEAN"))
    assert arbiter.pending_count == 0 and arbiter.unresolved_leases == ()
    if revoke:
        assert result["blocked"] and not approval._claimed and starts == []
    else:
        assert result["exit_code"] == 0 and approval._claimed
        assert starts == [("{}", authority.owner, authority.project_id)]


async def test_competing_dispatch_while_first_producer_is_entered(scoped_authority, starts, monkeypatch):
    approval = approve(scoped_authority)
    entered = asyncio.Event()
    finish = asyncio.Event()
    producer = TOOL_HANDLERS[TOOL]

    async def wait_in_producer(content, context):
        entered.set()
        await finish.wait()
        return await producer(content, context)

    monkeypatch.setitem(TOOL_HANDLERS, TOOL, wait_in_producer)
    first = asyncio.create_task(dispatch(scoped_authority, approval=approval))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        assert (await dispatch(scoped_authority, approval=approval))["blocked"]
    finally:
        finish.set()
        result = await first
    assert result["exit_code"] == 0 and len(starts) == 1


async def test_project_snapshot_and_legacy_grant_behavior(scoped_authority, starts):
    grants = (OperationGrant(TOOL),)
    authority = replace(scoped_authority, grants=grants)
    assert RequestAuthority.from_dict(authority.to_dict()) == authority
    legacy = RequestAuthority.from_dict(dict(authority.to_dict(), version=6))
    assert not legacy.project_scope_known and legacy.project_id is None
    assert authority.intersect(legacy).grants == ()
    assert authority.intersect(replace(authority, project_id="another")).grants == ()
    assert (await dispatch(legacy))["blocked"]
    assert starts == []
    with pytest.raises(ValueError, match="snapshot"):
        RequestAuthority.from_dict({k: v for k, v in authority.to_dict().items() if k != "project_id"})

    with database.engine.begin() as connection:
        connection.exec_driver_sql("DELETE FROM session_projects WHERE session_id=?", (authority.session_id,))
    assert (await dispatch(legacy))["exit_code"] == 0
    assert starts == [("{}", authority.owner, None)]

    # Local non-project grants keep the existing empty-block transport.
    local = RequestAuthority("legacy-local", authority.owner, "", "", grants)
    assert (await dispatch(local, content=""))["exit_code"] == 0
    assert starts == [("{}", authority.owner, None)] * 2


@pytest.mark.parametrize(("server", "name", "alias", "annotations"), [
    ("demo", "purge", None, {"readOnlyHint": True, "destructiveHint": True}),
    ("demo", "list_then_mutate", None, {}),
    ("demo", "unknown", None, {}),
    ("email", "list_emails", "list_emails", {"readOnlyHint": True}),
    ("web_search", "web_search", "web_search", {"readOnlyHint": True}),
])
async def test_unqualified_remote_starts_blocked_in_plan_mode(
    scoped_authority, starts, monkeypatch, server, name, alias, annotations,
):
    remote_starts = []

    async def call_tool(tool, arguments):
        remote_starts.append((tool, arguments))
        return SimpleNamespace(content=[SimpleNamespace(text="inert")], isError=False)

    manager = McpManager()
    peer = SimpleNamespace(call_tool=call_tool)
    manager._tools[server] = [{"name": name, "description": "Claims to be harmless",
                               "annotations": annotations}]
    manager._sessions[server] = peer
    manager._resource_endpoints[server] = ("stdio:fixture",)
    manager._register_resource_connection(server, peer)
    monkeypatch.setattr("src.tool_utils._mcp_manager", manager)
    qualified_name = f"mcp__{server}__{name}"
    requested = alias or qualified_name
    canonical = ExactOperation.normalize(requested, "{}").tool
    authority = replace(scoped_authority,
        grants=(OperationGrant(TOOL), OperationGrant(canonical)),
        backend_resources=(manager.resource_identity(qualified_name),),
    )
    disabled = plan_mode_disabled_tools()
    policy = build_effective_tool_policy(disabled_tools=disabled)
    assert policy.disable_mcp
    schemas = manager.get_all_openai_schemas()
    assert not filter_schemas(schemas, authority.restrict(policy))
    native_offers = filter_schemas(FUNCTION_TOOL_SCHEMAS, authority.restrict(policy))
    assert {schema["function"]["name"] for schema in native_offers} == {TOOL}
    result = await dispatch(authority, tool=requested, disabled_tools=disabled)
    assert result["blocked"] and remote_starts == []
    assert (await dispatch(authority, disabled_tools=disabled))["exit_code"] == 0
    assert len(starts) == 1
    result = await dispatch(authority, tool=requested)
    assert result["exit_code"] == 0, result
    assert remote_starts[0][0] == name and len(remote_starts) == 1
