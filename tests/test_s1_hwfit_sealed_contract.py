"""Exercise the sealed hardware-fit read across the real route boundary."""

from copy import deepcopy
from functools import wraps
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from src.agent_runtime.authority import ExactOperation, create_request_authority
from src.clean_agent_preview import (
    evaluate_preview_call, preview_tool_result_text, sealed_read_arguments,
)
from src.tool_policy import ToolPolicy
from src.tools.system import do_app_api
from src.turn_contract import RequiredReadOperation, required_read_operation_for_request
from tests.hwfit_publication_fixtures import publication_catalog  # noqa: F401


REQUEST = "Find the best model to run on my hardware"
PATH = "/api/hwfit/models"


def expected_args():
    return {"action": "call", "method": "GET", "path": PATH,
            "query": {"fit_only": True, "limit": 10, "sort": "fit"}}


def preview_allowed(args):
    return evaluate_preview_call(
        "app_api", args, REQUEST, contract_required_tools={"app_api"},
        turn_authorized_families={"cookbook_admin"},
    ).allowed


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
    app = FastAPI()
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
    sealed = sealed_read_arguments(
        contract, "app_api",
        {"action": "call", "method": "POST", "path": "/api/other", "query": {"host": "other"}},
    )
    assert preview_allowed(sealed)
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

    monkeypatch.setattr(tool_execution, "_owner_is_admin", lambda owner: owner == "admin")
    block = ToolBlock("app_api", json.dumps(sealed))
    for owner in ("member", None):
        authority = create_request_authority(REQUEST, owner=owner, policy=ToolPolicy())
        _, denied = await tool_execution.execute_tool_block(
            block, owner=owner, request_authority=authority,
            security_context=tool_execution.NO_TOOL_SECURITY_CONTEXT,
        )
        assert denied["exit_code"] == 1
        assert "requires an admin user" in denied["error"]
        assert len(requests) == 1 and len(probes) == 1

    authority = create_request_authority(REQUEST, owner="admin", policy=ToolPolicy())
    _, dispatched = await tool_execution.execute_tool_block(
        block, owner="admin", request_authority=authority,
        security_context=tool_execution.NO_TOOL_SECURITY_CONTEXT,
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
    contract = SimpleNamespace(required_read_operation=operation, routing_experiment="baseline")
    execution_args = sealed_read_arguments(contract, "app_api", {})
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
    assert not preview_allowed(args)
    authority = create_request_authority(REQUEST, policy=ToolPolicy())
    assert not authority.permits(ExactOperation.normalize("app_api", json.dumps(args)))


def test_native_exact_authority_accepts_only_canonical_hwfit_arguments():
    authority = create_request_authority(REQUEST, policy=ToolPolicy())
    assert authority.permits(ExactOperation.normalize("app_api", json.dumps(expected_args())))


@pytest.mark.parametrize("path", ["/api/hwfit/system", "/api/gallery/library"])
def test_other_sealed_paths_do_not_gain_query_authority(path):
    args = {"action": "call", "method": "GET", "path": path}
    assert preview_allowed(args)
    RequiredReadOperation("app_api", args)
    args["query"] = {"host": "other"}
    assert not preview_allowed(args)
    with pytest.raises(ValueError):
        RequiredReadOperation("app_api", args)
