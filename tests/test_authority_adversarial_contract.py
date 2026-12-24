"""Bounded algebraic and dispatcher checks for non-expanding authority."""
from dataclasses import replace
from itertools import product
import json

import pytest

from src.agent_runtime.authority import ExactOperation, OperationGrant, RequestAuthority, bind_request_authority
from src.agent_runtime.resources import NativeBackendResource
from src.tool_policy import ToolPolicy
from tests.approval_security_helpers import security_admin  # noqa: F401
from tests.test_approval_lifecycle_concurrency import exact, dispatch


def inert(grants=(), **kwargs):
    return RequestAuthority("algebra", "alice", "thread", "", grants,
        resource_roots=(), backend_resources=(), owned_scopes=(), launch_scopes=(),
        job_resources=(), browser_sessions=(), browser_pages=(), **kwargs)


def variants():
    grants = [(), (OperationGrant("bash"),), (OperationGrant("bash", inputs=frozenset({"one"})),),
              (OperationGrant("python"),), (OperationGrant("send_email"),)]
    return [inert(g, denied=frozenset({"bash"}) if deny else frozenset(),
                  block_all=block, disable_mcp=mcp)
            for g, deny, block, mcp in product(grants, (False, True), (False, True), (False, True))]


def operations():
    return [ExactOperation.normalize(tool, value) for tool, value in
            [("bash", "one"), ("bash", "two"), ("python", "one"),
             ("send_email", "{}"), ("mcp__email__send_email", "{}")]]


def test_bounded_intersection_roundtrip_continuation_and_policy_algebra():
    authorities, ops = variants(), operations()
    assert len(authorities) == 40 and len(ops) == 5
    for authority in authorities:
        restored = RequestAuthority.from_dict(json.loads(json.dumps(authority.to_dict())))
        assert restored == authority
        continuation = restored.continuation(owner="alice", session_id="thread")
        assert continuation.inherited
        for op in ops:
            assert restored.permits(op) == authority.permits(op)
            assert not continuation.permits(op) or authority.permits(op)
    # 1,600 parent/child pairs, five operations each. No random fuzzing.
    for parent, child in product(authorities, repeat=2):
        narrowed = parent.intersect(child)
        assert narrowed.inherited and narrowed.denied >= parent.denied | child.denied
        assert narrowed.block_all == (parent.block_all or child.block_all)
        assert narrowed.disable_mcp == (parent.disable_mcp or child.disable_mcp)
        for op in ops:
            assert not narrowed.permits(op) or (parent.permits(op) and child.permits(op))
        same_scope = parent.grants == child.grants
        expected = (same_scope and child.denied >= parent.denied
                    and (not parent.block_all or child.block_all)
                    and (not parent.disable_mcp or child.disable_mcp))
        assert child.is_policy_restriction_of(parent) is expected


@pytest.mark.parametrize("field,value", [("owner", "bob"), ("session_id", "other"),
    ("workspace", "/different"), ("request_id", "other"), ("inherited", True),
    ("backend_resources", (NativeBackendResource("bash"),))])
def test_rebinding_changed_identity_or_resources_keeps_child_provenance(field, value):
    parent = inert((OperationGrant("bash"),))
    changed = replace(parent, **{field: value})
    assert not changed.is_policy_restriction_of(parent)
    with bind_request_authority(parent):
        with bind_request_authority(changed) as effective:
            assert effective.inherited
            if field in {"owner", "session_id", "workspace"}:
                assert effective.grants == ()
            assert effective.backend_resources == ()


@pytest.mark.parametrize("disabled", ["send_email", "mcp__email__send_email"])
def test_canonical_email_alias_cannot_remove_policy_or_mcp_prohibition(disabled):
    parent = inert((OperationGrant("send_email"),)).restrict(disabled_tools={disabled})
    for op in operations()[-2:]:
        assert parent.restricted(op) and not parent.permits(op)
    mcp_disabled = inert((OperationGrant("send_email"),)).restrict(ToolPolicy(disable_mcp=True))
    assert mcp_disabled.permits(operations()[-2])
    assert not mcp_disabled.permits(operations()[-1])


@pytest.mark.parametrize("payload", ['{"path":"a","path":"b"}', '{"value":NaN}', '{"value":Infinity}'])
def test_ambiguous_or_nonfinite_structured_operations_fail_closed(payload):
    with pytest.raises(ValueError):
        ExactOperation.normalize("write_file", payload)


@pytest.mark.parametrize("field,value", [("version", True), ("inherited", 0), ("block_all", "false"),
    ("resource_roots", None), ("backend_resources", {}), ("browser_pages", None),
    ("launch_scopes", [None]), ("owned_scopes", [None])])
def test_malformed_snapshot_cannot_reseal_or_restore_authority(field, value):
    snapshot = inert((OperationGrant("bash"),)).to_dict()
    snapshot[field] = value
    with pytest.raises((ValueError, TypeError, KeyError, AttributeError)):
        RequestAuthority.from_dict(snapshot)


@pytest.mark.parametrize("changed", ["owner", "session", "request", "workspace", "path", "policy", "inherited"])
async def test_approval_does_not_cross_identity_path_or_policy_boundaries(security_admin, changed):
    authority = RequestAuthority("negative", "alice", "thread", str(security_admin),
                                 (OperationGrant("get_workspace"),))
    original = (authority, "write_file", "effect.txt\nprotected")
    grant = exact(original)
    content = original[2]
    if changed == "owner":
        authority = replace(authority, owner="bob", resource_roots=(), owned_scopes=())
    elif changed == "session":
        authority = replace(authority, session_id="other", owned_scopes=())
    elif changed == "request":
        authority = replace(authority, request_id="other")
    elif changed == "workspace":
        authority = replace(authority, workspace=str(security_admin / "other"))
    elif changed == "path":
        content = "/workspace/effect.txt\nprotected"
    elif changed == "policy":
        authority = authority.restrict(disabled_tools={"write_file"})
    else:
        authority = authority.intersect(replace(authority))
    _, denied = await dispatch((authority, "write_file", content), grant)
    assert denied.get("blocked") is True and not grant._claimed, denied
    assert not (security_admin / "effect.txt").exists()
