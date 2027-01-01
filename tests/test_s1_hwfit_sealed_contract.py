"""Exercise the sealed hardware-fit read across the real route boundary.

The canonical engine does not rewrite a model proposal into the sealed read.
It resolves the grant from the sealed arguments, rejects any proposal that
differs from them, and dispatches the exact call.
"""

from copy import deepcopy
from functools import wraps
import json
from types import SimpleNamespace
from unittest import mock

import httpx
import pytest
from fastapi import FastAPI

from backend.agent.capabilities import approval_eligible, resolve_capabilities
from backend.agent.compact_responses import preview_tool_result_text
from src.agent_runtime.authority import ExactOperation, create_request_authority
from src.agent_runtime.canonical_engine import validate_batch
from src.agent_runtime.canonical_provider import CandidateRound
from src.tool_policy import ToolPolicy
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
from src.tools.system import do_app_api
from src.turn_contract import RequiredReadOperation, required_read_operation_for_request
from tests.helpers.agent_identity import accept_agent_tools
from tests.hwfit_publication_fixtures import publication_catalog  # noqa: F401


REQUEST = "Find the best model to run on my hardware"
PATH = "/api/hwfit/models"


def expected_args():
    return {"action": "call", "method": "GET", "path": PATH,
            "query": {"fit_only": True, "limit": 10, "sort": "fit"}}


APP_API_SCHEMA = [s for s in FUNCTION_TOOL_SCHEMAS if s["function"]["name"] == "app_api"]


def canonical_accepts(args, operation):
    """The canonical all-or-nothing batch check for one proposed app_api call."""
    proposal = CandidateRound(calls=[{"id": "c1", "name": "app_api", "arguments": json.dumps(args)}],
                              native_seen=True)
    try:
        validate_batch(proposal, APP_API_SCHEMA, set(), required_read=operation)
    except ValueError:
        return False
    return True


def approvable_exactly(args):
    """Harness V2 grants no generic app_api call without exact approval."""
    operation = required_read_operation_for_request(REQUEST)
    contract = SimpleNamespace(required_read_operation=operation, approvable={"app_api"},
                               permits=lambda tool: True)
    approver = SimpleNamespace(owner="admin", permits_approval=lambda operation: True, approval_grants=(),
                               approvable=frozenset({"app_api"}), grants=(), delegated_credential=False)
    proposed = ExactOperation.normalize("app_api", json.dumps(args))
    with mock.patch("src.tool_security.owner_is_admin_or_single_user", lambda owner: owner == "admin"):
        return approval_eligible(approver, proposed, contract=contract)


@pytest.mark.asyncio
async def test_sealed_hwfit_read_reaches_real_ranker(publication_catalog, monkeypatch):
    from routes.hwfit_routes import setup_hwfit_routes
    from services.hwfit import fit, hardware

    system = {
        "backend": "cpu_x86", "has_gpu": False, "gpu_count": 0,
        "gpu_vram_gb": 0, "total_ram_gb": 64.0, "available_ram_gb": 64.0,
        "gpus": [], "gpu_groups": [],
    }
    probes, rankings, requests = [], [], []
    monkeypatch.setattr(hardware, "detect_system", lambda **kw: probes.append(kw) or deepcopy(system))
    real_rank = fit.rank_models

    @wraps(real_rank)
    def rank(system, **kw):
        rankings.append(kw)
        return real_rank(system, **kw)

    monkeypatch.setattr(fit, "rank_models", rank)
    app = accept_agent_tools(FastAPI())
    app.include_router(setup_hwfit_routes())
    client_class = httpx.AsyncClient

    async def record(request):
        requests.append((request.method, request.url.path, dict(request.url.params)))

    def loopback_client(**kw):
        return client_class(transport=httpx.ASGITransport(app=app),
                            event_hooks={"request": [record]}, **kw)

    monkeypatch.setattr(httpx, "AsyncClient", loopback_client)
    operation = required_read_operation_for_request(REQUEST)
    contract = SimpleNamespace(required_read_operation=operation, routing_experiment="baseline")
    drifted = {"action": "call", "method": "POST", "path": "/api/other", "query": {"host": "other"}}
    assert not canonical_accepts(drifted, contract.required_read_operation)
    sealed = operation.execution_args()
    assert canonical_accepts(sealed, contract.required_read_operation)
    assert approvable_exactly(sealed) and not approvable_exactly(drifted)
    result = await do_app_api(json.dumps(sealed), owner="admin")

    assert result["exit_code"] == 0, result
    assert sealed == expected_args()
    assert requests == [("GET", PATH, {"fit_only": "true", "limit": "10", "sort": "fit"})]
    assert len(probes) == 1 and not probes[0]["host"] and not probes[0]["ssh_port"]
    assert rankings[0]["fit_only"] is True
    assert rankings[0]["limit"] == 10 and rankings[0]["sort"] == "fit"
    assert result["json"]["system"]["backend"] == "cpu_x86"
    assert 0 < len(result["json"]["models"]) <= 10
    assert preview_tool_result_text(result, "app_api", sealed).startswith(
        f"GET {PATH} -> 200"
    )

    # The internal HTTP token is not user authorization. The actual dispatcher
    # must still enforce the admin gate before issuing any loopback request.
    from src import tool_execution
    from src.tool_types import ToolBlock

    from src.tool_approvals import ToolApprovalStore
    from src.tool_capabilities import ToolRunSecurityContext, capabilities_for_action

    monkeypatch.setattr(tool_execution, "_owner_is_admin", lambda owner: owner == "admin")
    content = json.dumps(sealed)
    block = ToolBlock("app_api", content)
    store = ToolApprovalStore()

    def approved(owner, authority):
        # Harness V2 dispatches app_api only through a consumed exact approval.
        pending = store.create(owner=owner, session_id="hwfit", origin_run_id="run", tool_name="app_api",
                               content=content, workspace="", request_authority=authority,
                               external_untrusted_context_seen=True,
                               capabilities=capabilities_for_action("app_api", content))
        return store.consume(pending.approval_id, decision="approve", owner=owner, session_id="hwfit",
                             allow_continuation=False)

    for owner in ("member", None):
        authority = create_request_authority(REQUEST, owner=owner, session_id="hwfit", policy=ToolPolicy())
        _, unapproved = await tool_execution.execute_tool_block(
            block, owner=owner, session_id="hwfit", request_authority=authority,
            security_context=tool_execution.NO_TOOL_SECURITY_CONTEXT,
        )
        assert unapproved["exit_code"] == 1
        _, denied = await tool_execution.execute_tool_block(
            block, owner=owner, session_id="hwfit", request_authority=authority,
            exact_approval=approved(owner, authority),
            security_context=ToolRunSecurityContext(external_untrusted_context_seen=True),
        )
        assert denied["exit_code"] == 1
        assert "requires an admin user" in denied["error"]
        assert len(requests) == 1 and len(probes) == 1

    authority = create_request_authority(REQUEST, owner="admin", session_id="hwfit", policy=ToolPolicy())
    _, unapproved = await tool_execution.execute_tool_block(
        block, owner="admin", session_id="hwfit", request_authority=authority,
        security_context=tool_execution.NO_TOOL_SECURITY_CONTEXT,
    )
    assert unapproved["exit_code"] == 1 and len(requests) == 1
    _, dispatched = await tool_execution.execute_tool_block(
        block, owner="admin", session_id="hwfit", request_authority=authority,
        exact_approval=approved("admin", authority),
        security_context=ToolRunSecurityContext(external_untrusted_context_seen=True),
    )
    assert dispatched["exit_code"] == 0, dispatched
    assert dispatched["json"] == result["json"]
    assert requests[0] == requests[1] and len(requests) == 2


def test_sealed_query_is_copied_and_immutable():
    args = expected_args()
    operation = RequiredReadOperation("app_api", args)
    args["query"]["limit"] = 99
    assert operation.args["query"]["limit"] == 10
    with pytest.raises(TypeError):
        operation.args["query"]["limit"] = 99
    audit = operation.audit()
    assert json.loads(json.dumps(audit))["args"] == expected_args()
    audit["args"]["query"]["limit"] = 99
    assert operation.args["query"]["limit"] == 10
    execution_args = operation.execution_args()
    execution_args["query"]["limit"] = 99
    assert operation.args["query"]["limit"] == 10


@pytest.mark.parametrize("changes", [
    {"method": "POST"},
    {"path": "/api/hwfit/models?fit_only=true&limit=10&sort=fit"},
    {"path": "/api/hwfit/../hwfit/models"},
    {"path": "/api/hwfit/%6dodels"},
    {"path": "/api/cookbook/state"},
    {"query": {"fit_only": False, "limit": 10, "sort": "fit"}},
    {"query": {"fit_only": 1, "limit": 10, "sort": "fit"}},
    {"query": {"fit_only": "true", "limit": 10, "sort": "fit"}},
    {"query": {"fit_only": True, "limit": 10.0, "sort": "fit"}},
    {"query": {"fit_only": True, "limit": 100, "sort": "fit"}},
    {"query": {"fit_only": True, "limit": 10, "sort": "newest"}},
    {"query": {"fit_only": True, "limit": 10, "sort": "fit", "host": "other"}},
    {"query": {"fit_only": True, "limit": 10, "sort": "fit", "refresh_catalog": True}},
    {"query": {}},
    {"body": {}},
])
def test_sealed_hwfit_query_denies_drift(changes):
    args = expected_args() | changes
    with pytest.raises(ValueError):
        RequiredReadOperation("app_api", args)
    assert not canonical_accepts(args, required_read_operation_for_request(REQUEST))
    assert approvable_exactly(args) is False
    authority = create_request_authority(REQUEST, policy=ToolPolicy())
    assert not authority.permits(ExactOperation.normalize("app_api", json.dumps(args)))


def test_native_exact_authority_accepts_only_canonical_hwfit_arguments():
    # The sealed read is never a standing app_api grant: it is approvable,
    # and only with its canonical arguments.
    authority = create_request_authority(REQUEST, policy=ToolPolicy())
    sealed = ExactOperation.normalize("app_api", json.dumps(expected_args()))
    assert not authority.permits(sealed)
    assert "app_api" in authority.approvable
    assert approvable_exactly(expected_args()) is True
    resolution = resolve_capabilities(candidates={"app_api"}, policy=ToolPolicy(),
                                      required_read=required_read_operation_for_request(REQUEST))
    assert "app_api" in resolution.approvable
    assert all(grant.tool != "app_api" for grant in resolution.grants)


@pytest.mark.parametrize("path", ["/api/hwfit/system", "/api/gallery/library"])
def test_other_sealed_paths_do_not_gain_query_authority(path):
    args = {"action": "call", "method": "GET", "path": path}
    operation = RequiredReadOperation("app_api", args)
    assert canonical_accepts(args, operation)
    args["query"] = {"host": "other"}
    assert not canonical_accepts(args, operation)
    with pytest.raises(ValueError):
        RequiredReadOperation("app_api", args)
