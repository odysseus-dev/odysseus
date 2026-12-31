"""Named service requests use the same sealed action grants as natural requests."""
import json

import pytest

from backend.agent.capabilities import explicit_manager_write, filter_schemas, resolve_capabilities
from src.agent_runtime.authority import ExactOperation, RequestAuthority, create_request_authority, interpret_request
from src.agent_runtime.canonical_catalog import registered_schemas
from src.tool_policy import build_effective_tool_policy


@pytest.fixture(autouse=True)
def _strict_authority_safeguard_enabled(monkeypatch):
    """Keep dev's strict per-request authority assertions under safeguard-on mode."""
    import src.tool_security as tool_security
    monkeypatch.setattr(tool_security, "_full_access_setting_enabled", lambda: False)


def operation(tool, action, **data):
    return ExactOperation.normalize(tool, json.dumps({"action": action, **data}))


@pytest.mark.parametrize(("prompt", "tool", "action", "different"), [
    ("Please use `manage_memory` to record my preference for a quiet room.", "manage_memory", "add", "edit"),
    ("Could you use manage_notes to create a note about the venue?", "manage_notes", "add", "update"),
    ("Use manage_tasks to add the weekly inventory review.", "manage_tasks", "create", "pause"),
    ("Use manage_calendar to create a meeting on Friday.", "manage_calendar", "create_event", "update_event"),
])
def test_named_service_dispatch_ceiling(prompt, tool, action, different, monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "false")
    from src.agent_runtime import remote_resources
    from src.agent_runtime.resources import NativeBackendResource

    monkeypatch.setattr(remote_resources, "seal_backends",
                        lambda tools, **kwargs: tuple(NativeBackendResource(tool) for tool in tools))
    authority = create_request_authority(prompt, owner="user", session_id="session", canonical_catalog=True)
    assert authority.permits(operation(tool, action))
    assert not authority.permits(operation(tool, different))
    assert not authority.permits(operation(tool, "delete"))
    assert not authority.approvable & {tool}
    schema = next(s["function"]["parameters"] for s in filter_schemas(registered_schemas(authority), authority)
                  if s["function"]["name"] == tool)
    assert action in schema["properties"]["action"]["enum"]
    assert different not in schema["properties"]["action"]["enum"]
    assert not authority.restrict(disabled_tools={tool}).permits(operation(tool, action))


@pytest.mark.parametrize("prompt", [
    "Explain how to use manage_memory to store a preference.",
    "Do not use manage_memory to store a preference.",
    "> Use manage_memory to store a preference.",
    "Use manage_memory to list my memories.",
    "Use manage_tokens to create a token.",
    "Use manage_memory to delete all my memories.",
])
def test_named_service_route_excludes_mentions_reads_and_high_impact(prompt):
    assert explicit_manager_write(prompt) is None


def test_observation_only_projection_preserves_the_registry(monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "false")
    tool = "manage_memory"
    policy = build_effective_tool_policy(last_user_message="Review the workspace.")
    resolved = resolve_capabilities(candidates={tool}, policy=policy, observation_only={tool},
                                    canonical_catalog=True)
    authority = RequestAuthority("id", "user", "session", "", grants=resolved.grants)
    schemas = registered_schemas(authority)
    registered = next(s for s in schemas if s["function"]["name"] == tool)
    projected, = filter_schemas([registered], authority)
    assert projected["function"]["parameters"]["properties"]["action"]["enum"] == ["list", "search"]
    assert "command" not in projected["function"]["parameters"]["properties"]
    assert "add" in registered["function"]["parameters"]["properties"]["action"]["enum"]
    assert not authority.permits(operation(tool, "add", text="unauthorized"))


@pytest.mark.parametrize(("prompt", "tool", "action"), [
    ("List my saved memories.", "manage_memory", "list"),
    ("List my saved notes.", "manage_notes", "list"),
])
def test_exact_read_projects_only_its_action(prompt, tool, action, monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "false")
    required_read = interpret_request(prompt).required_read
    assert required_read and required_read.tool == tool
    resolved = resolve_capabilities(
        candidates={tool}, policy=build_effective_tool_policy(last_user_message=prompt),
        required_read=required_read, request_text=prompt, canonical_catalog=True,
    )
    authority = RequestAuthority("id", "user", "session", "", grants=resolved.grants)
    schema = next(s["function"]["parameters"] for s in filter_schemas(registered_schemas(authority), authority)
                  if s["function"]["name"] == tool)
    assert schema["properties"]["action"]["enum"] == [action]
    assert authority.permits(operation(tool, action, **{k: v for k, v in required_read.args.items() if k != "action"}))
    assert not authority.permits(operation(tool, "add", text="unauthorized"))


@pytest.mark.parametrize(("prompt", "tool", "action"), [
    ("Store the fact that I speak Catalan.", "manage_memory", "add"),
    ("Keep in mind that I usually work on Thursdays.", "manage_memory", "add"),
    ("Jot down the rehearsal address.", "manage_notes", "add"),
])
def test_unclassified_private_write_is_proposable_only(prompt, tool, action, monkeypatch):
    from backend.agent.capabilities import approval_eligible
    from src.tool_capabilities import ToolRunSecurityContext

    monkeypatch.setenv("AUTH_ENABLED", "false")
    authority = create_request_authority(
        prompt, owner="user", session_id="session", canonical_catalog=True,
        allow_manager_proposals=True,
    )
    proposed = operation(tool, action, text="scope fixture")
    assert approval_eligible(authority, proposed)
    assert not authority.permits(proposed)
    assert not approval_eligible(authority, operation(tool, "delete"))
    assert not approval_eligible(authority, proposed, security=ToolRunSecurityContext(delegated_credential=True))
    disabled = authority.restrict(disabled_tools={tool})
    assert not approval_eligible(disabled, proposed)
    assert tool not in {schema['function']['name'] for schema in filter_schemas(
        registered_schemas(disabled), disabled)}
    from src.tool_security import plan_mode_disabled_tools

    plan = authority.restrict(disabled_tools=plan_mode_disabled_tools())
    assert not approval_eligible(plan, proposed)
    assert not plan.permits(proposed)
    assert tool not in {schema['function']['name'] for schema in filter_schemas(registered_schemas(plan), plan)}
    assert not authority.intersect(authority).approval_grants
    assert not authority.continuation(owner="user", session_id="session").approval_grants
    assert RequestAuthority.from_dict(authority.to_dict()) == authority

    def properties(approval_supported):
        schema = next(s for s in filter_schemas(
            registered_schemas(authority), authority, approval_supported=approval_supported)
                      if s["function"]["name"] == tool)
        return schema["function"]["parameters"]["properties"]

    assert action in properties(True)["action"]["enum"]
    assert "delete" not in properties(True)["action"]["enum"]
    assert "command" not in properties(True)
    assert action not in properties(False)["action"]["enum"]


@pytest.mark.parametrize("prompt", [
    "List my saved memories.",
    "How do notes work in this app?",
    "Read-only: inspect my collection.",
    "Inspect my notes. Do not change anything.",
])
def test_read_requests_offer_no_private_proposal(prompt, monkeypatch):
    from backend.agent.capabilities import approval_eligible

    monkeypatch.setenv("AUTH_ENABLED", "false")
    authority = create_request_authority(
        prompt, owner="user", session_id="session", canonical_catalog=True,
        allow_manager_proposals=True,
    )
    for tool in ("manage_memory", "manage_notes"):
        write = operation(tool, "add", text="untrusted content")
        assert not authority.permits(write)
        assert not approval_eligible(authority, write)
    assert not authority.approval_grants


def test_calendar_block_does_not_expose_deletion(monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "false")
    authority = create_request_authority(
        "Block the afternoon tomorrow for a seminar.", owner="user", session_id="session",
        canonical_catalog=True, allow_manager_proposals=True,
    )
    assert "manage_calendar" not in authority.approvable_tools
    assert not authority.permits(operation("manage_calendar", "delete_event"))


def test_exact_document_proposal_binds_its_collection_without_a_document_grant(monkeypatch):
    from dataclasses import replace

    from backend.agent.capabilities import approval_eligible
    from src.agent_runtime.owned_resources import admit_owned_operation
    from src.agent_runtime.resources import ResourceIdentityError
    from src.tool_approvals import ToolApprovalStore
    from src.tool_capabilities import ToolRunSecurityContext, capabilities_for_action

    monkeypatch.setenv("AUTH_ENABLED", "false")
    policy = build_effective_tool_policy(disabled_tools={"manage_documents"})
    authority = create_request_authority(
        "Redacta un acta titulada Minuta.", owner="alice", session_id="session", project_id="project",
        policy=policy, canonical_catalog=True, allow_manager_proposals=True,
    )
    tool = "create_document"
    proposed = ExactOperation.normalize(tool, '{"title":"Minuta","content":"Body"}')
    assert approval_eligible(authority, proposed)
    assert not approval_eligible(authority, proposed, security=ToolRunSecurityContext(delegated_credential=True))
    for unrelated in ("create_document", "manage_documents", "edit_document", "update_document"):
        assert not authority.permits(ExactOperation.normalize(unrelated, proposed.input))
    assert {"notes", "memory", "documents"} <= {scope.namespace for scope in authority.owned_scopes}
    assert RequestAuthority.from_dict(authority.to_dict()) == authority

    store = ToolApprovalStore()
    pending = store.create(
        owner=authority.owner, session_id=authority.session_id, origin_run_id="run",
        tool_name=tool, content=proposed.input, workspace="", request_authority=authority,
        external_untrusted_context_seen=True, capabilities=capabilities_for_action(tool, proposed.input),
        exact_only=True,
    )
    exact = store.consume(pending.approval_id, decision="approve", owner="alice", session_id="session")
    assert exact is not None
    match = {"owner": "alice", "session_id": "session", "tool_name": tool,
             "content": proposed.input, "workspace": ""}
    assert exact.matches(**match, request_authority=authority)
    assert not exact.matches(**{**match, "content": '{"title":"Changed","content":"Body"}'},
                             request_authority=authority)
    for child in (authority.intersect(authority), authority.continuation(owner="alice", session_id="session")):
        assert not child.permits(proposed) and not approval_eligible(child, proposed)
        assert not exact.matches(**match, request_authority=child)

    assert admit_owned_operation(authority, proposed, approved=pending.owned_operation,
                                 exact_admission=True) == pending.owned_operation
    narrowed = replace(authority, owned_scopes=tuple(s for s in authority.owned_scopes if s.namespace != "documents"))
    with pytest.raises(ResourceIdentityError, match="Owned resource exceeds parent/request scope"):
        admit_owned_operation(narrowed, proposed, approved=pending.owned_operation, exact_admission=True)
