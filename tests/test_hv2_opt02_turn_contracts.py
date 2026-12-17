"""OPT-02 regressions: canonical turn-contract parity and companion discovery."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading

import pytest

from backend.agent.capabilities import WORKSPACE_TOOLS
from src.agent_loop import stream_agent_loop
from src.agent_runtime.authority import bind_request_authority, create_request_authority
from src.tool_policy import ToolPolicy
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
from src.turn_contract import FAMILY_TOOLS, resolve_turn_contract


class _FakeProvider:
    def __init__(self) -> None:
        outer = self
        self.calls: list[dict] = []

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                outer.calls.append(body)
                chunks = [
                    "data: " + json.dumps({"choices": [{"delta": {"content": "Plain text answer"}}]}) + "\n\n",
                    "data: " + json.dumps({"choices": [{"delta": {}, "finish_reason": "stop"}]}) + "\n\n",
                    "data: [DONE]\n\n",
                ]
                payload = "".join(chunks).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}/v1"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _enable_canonical_env(monkeypatch) -> None:
    from core.database import engine
    from src.agent_runtime.tool_policy_authority import initialize_tool_policy

    monkeypatch.setenv("ODYSSEUS_HV2_ACTIVATE", "1")
    monkeypatch.setenv("ODYSSEUS_CANONICAL_ENGINE_CANDIDATE", "1")
    monkeypatch.setenv("ODYSSEUS_HELD_NATIVE_AUTHORITY_ENABLED", "1")
    monkeypatch.setenv("AUTH_ENABLED", "1")
    monkeypatch.setenv("LOCALHOST_BYPASS", "false")
    monkeypatch.setenv("WEB_CONCURRENCY", "1")
    initialize_tool_policy(engine)


@pytest.mark.asyncio
async def test_opt02_unknown_capability_proceeds_to_inference(monkeypatch):
    _enable_canonical_env(monkeypatch)
    provider = _FakeProvider()
    try:
        contract = resolve_turn_contract(
            capabilities=["unknown"],
            schemas=FUNCTION_TOOL_SCHEMAS,
            policy=ToolPolicy(),
        )
        authority = create_request_authority("Say hello", owner="alice", session_id="sess-1")
        events = []
        with bind_request_authority(authority):
            async for chunk in stream_agent_loop(
                endpoint_url=provider.url,
                model="test-model",
                messages=[{"role": "user", "content": "Say hello"}],
                headers={},
                turn_contract=contract,
                session_id="sess-1",
                owner="alice",
                disabled_tools=(),
                request_authority=authority,
            ):
                events.append(chunk)

        assert len(provider.calls) == 1
        assert any("Plain text answer" in e for e in events)
        assert not any("The required tools are unavailable for this request." in e for e in events)
    finally:
        provider.close()


@pytest.mark.asyncio
async def test_opt02_unavailable_routed_capability_does_not_block_inference(monkeypatch):
    _enable_canonical_env(monkeypatch)
    provider = _FakeProvider()
    try:
        contract = resolve_turn_contract(
            capabilities=["calendar"],
            schemas=FUNCTION_TOOL_SCHEMAS,
            policy=ToolPolicy(disabled_tools=frozenset({"manage_calendar"})),
        )
        assert contract.unavailable == frozenset({"manage_calendar"})
        authority = create_request_authority("Add event to calendar", owner="alice", session_id="sess-1")
        events = []
        with bind_request_authority(authority):
            async for chunk in stream_agent_loop(
                endpoint_url=provider.url,
                model="test-model",
                messages=[{"role": "user", "content": "Add event to calendar"}],
                headers={},
                turn_contract=contract,
                session_id="sess-1",
                owner="alice",
                disabled_tools=("manage_calendar",),
                request_authority=authority,
            ):
                events.append(chunk)

        assert len(provider.calls) == 1
        assert all(schema["function"]["name"] != "manage_calendar"
                   for schema in provider.calls[0].get("tools", []))
        assert any("Plain text answer" in e for e in events)
    finally:
        provider.close()


def test_opt02_companion_discovery_document_pdf_and_todowrite(tmp_path):
    from dataclasses import replace
    from src.agent_runtime.authority import OperationGrant

    ws = tmp_path / "ws"
    ws.mkdir()
    authority = create_request_authority(
        "Create a document about the workspace",
        owner=None,
        session_id="sess-1",
        workspace=str(ws),
    )
    existing = {g.tool for g in authority.grants}
    extra_grants = tuple(
        OperationGrant(t) for t in ("read_file", "ls", "glob") if t not in existing
    )
    authority = replace(authority, grants=authority.grants + extra_grants)
    doc_contract = resolve_turn_contract(
        capabilities=["documents"],
        schemas=FUNCTION_TOOL_SCHEMAS,
        policy=ToolPolicy(),
        selected_tools={"create_document"},
        message="Create a document about the workspace",
        request_authority=authority,
    )
    assert {"create_document", "read_file", "ls", "glob"} <= doc_contract.offered

    pdf_authority = create_request_authority(
        "Read report.pdf in the workspace",
        owner=None,
        session_id="sess-1",
        workspace=str(ws),
    )
    if "pdf_extract" not in {g.tool for g in pdf_authority.grants}:
        pdf_authority = replace(pdf_authority, grants=pdf_authority.grants + (OperationGrant("pdf_extract"),))
    pdf_contract = resolve_turn_contract(
        capabilities=["shell_files", "search_browser"],
        schemas=FUNCTION_TOOL_SCHEMAS,
        policy=ToolPolicy(),
        selected_tools={"read_file"},
        message="Read report.pdf in the workspace",
        request_authority=pdf_authority,
    )
    assert {"read_file", "pdf_extract"} <= pdf_contract.offered

    assert "todowrite" in FAMILY_TOOLS["shell_files"]
    assert "todowrite" in WORKSPACE_TOOLS
