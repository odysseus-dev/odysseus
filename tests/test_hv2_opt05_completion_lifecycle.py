"""OPT-05 regressions: duplicate [DONE] trailer tolerance and terminal lifecycle."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time

import pytest

from src.agent_loop import stream_agent_loop
from src.agent_runtime.authority import bind_request_authority, create_request_authority
from src.agent_runtime.canonical_provider import CandidateRound
from src.agent_runtime.canonical_selection import candidate_enrollment
from src.tool_policy import ToolPolicy
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
from src.turn_contract import resolve_turn_contract


class _DuplicateDoneProvider:
    def __init__(self, *, late_eof_s: float = 0.0) -> None:
        self._late_eof_s = late_eof_s

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                body = (
                    f"data: {json.dumps({'choices': [{'delta': {'content': 'Final answer.'}}]})}\n\n"
                    f"data: {json.dumps({'choices': [{'delta': {}, 'finish_reason': 'stop'}]})}\n\n"
                    "data: [DONE]\n\n"
                    "data: [DONE]\n\n"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                if late_eof_s > 0:
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    self.wfile.write(f"{len(body):x}\r\n".encode("ascii") + body + b"\r\n")
                    self.wfile.flush()
                    time.sleep(late_eof_s)
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                else:
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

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
async def test_opt05_duplicate_done_trailer_completes_once(monkeypatch):
    _enable_canonical_env(monkeypatch)
    provider = _DuplicateDoneProvider()
    try:
        contract = resolve_turn_contract(
            capabilities=["unknown"],
            schemas=FUNCTION_TOOL_SCHEMAS,
            policy=ToolPolicy(),
        )
        authority = create_request_authority("Say hi", owner="alice", session_id="sess-1")
        events = []
        with bind_request_authority(authority), candidate_enrollment():
            async for chunk in stream_agent_loop(
                endpoint_url=provider.url,
                model="test-model",
                messages=[{"role": "user", "content": "Say hi"}],
                headers={},
                turn_contract=contract,
                session_id="sess-1",
                owner="alice",
                disabled_tools=(),
                request_authority=authority,
            ):
                events.append(chunk)

        assert any("Final answer." in e for e in events)
        assert events.count("data: [DONE]\n\n") == 1
        assert not any("Duplicate completion event" in e for e in events)
    finally:
        provider.close()


@pytest.mark.asyncio
async def test_opt05_late_eof_after_duplicate_done_still_fails_bounded_settlement(monkeypatch):
    _enable_canonical_env(monkeypatch)
    from src.llm_core import _OPENAI_TRAILER_DRAIN_TIMEOUT_S
    provider = _DuplicateDoneProvider(late_eof_s=_OPENAI_TRAILER_DRAIN_TIMEOUT_S + 0.15)
    try:
        contract = resolve_turn_contract(
            capabilities=["unknown"],
            schemas=FUNCTION_TOOL_SCHEMAS,
            policy=ToolPolicy(),
        )
        authority = create_request_authority("Say hi", owner="alice", session_id="sess-1")
        events = []
        with bind_request_authority(authority), candidate_enrollment():
            async for chunk in stream_agent_loop(
                endpoint_url=provider.url,
                model="test-model",
                messages=[{"role": "user", "content": "Say hi"}],
                headers={},
                turn_contract=contract,
                session_id="sess-1",
                owner="alice",
                disabled_tools=(),
                request_authority=authority,
            ):
                events.append(chunk)

        assert any("Incomplete provider stream" in e for e in events)
    finally:
        provider.close()


def test_opt05_candidate_round_still_rejects_duplicate_done():
    rr = CandidateRound()
    rr.observe("data: [DONE]\n\n")
    with pytest.raises(ValueError, match="Duplicate completion event"):
        rr.observe("data: [DONE]\n\n")
