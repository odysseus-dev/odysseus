"""The agent can only use a connected service whose name and endpoints it is told."""
import json

import pytest

from src import integrations
from src.agent_runtime.authority import create_request_authority
from src.agent_runtime.canonical_catalog import registered_schemas
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
from tests.approval_security_helpers import security_admin  # noqa: F401


@pytest.fixture
def connected(monkeypatch):
    rows = [
        {"id": "a1", "name": "Reader", "description": "GET /v1/entries - list articles", "api_key": "secret-key"},
        {"id": "b2", "name": "Forge", "description": "GET /repos", "enabled": False},
    ]
    monkeypatch.setattr(integrations, "load_integrations", lambda: rows)
    return rows


def _api_call():
    authority = create_request_authority("Which articles are unread?", owner="alice", session_id="s1",
                                         canonical_catalog=True)
    declared = {grant.tool for grant in authority.grants} | authority.approvable
    schema = next(s for s in registered_schemas(authority) if s["function"]["name"] == "api_call")
    return "api_call" in declared, json.dumps(schema)


def test_the_tool_lists_enabled_integrations_with_their_endpoints(connected, security_admin):
    offered, schema = _api_call()
    assert offered
    assert "Reader" in schema and "/v1/entries" in schema
    assert "Forge" not in schema and "secret-key" not in schema
    assert "Reader" not in json.dumps(FUNCTION_TOOL_SCHEMAS)


def test_the_tool_is_not_offered_when_every_integration_is_off(connected, security_admin):
    connected[0]["enabled"] = False
    assert not _api_call()[0]
