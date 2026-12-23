"""Maintained regressions for F-ACT-01, F-ACT-02, F-REACC-01, and F-REACC-02.

Covers:
- Server-owned execution_path and execution_attempted accounting across all
  lifecycle states (proposed, denied, pending approval, rejected dispatch,
  entered/failed/succeeded execution, durable settlement, unknown state, and
  untrusted tool-output override immunity).
- Live authenticated HTTP ingress attribution matrix (legacy, canonical
  compatibility, exact-approval continuation, forced-tool legacy fallback,
  failed tool execution, authorization denial, durable native create_document,
  unsupported held-native refusal, and persisted tool_events).
- Native HTTP and canonical compatibility conversation history retention:
  within-budget retention & ordering, oversized-budget trimming with recent
  retention, multi-turn live continuity, session/owner isolation, exact-once
  current-message deduplication & cutoff, and fail-closed revocation/stale
  incarnation & forged approval-metadata stripping.
"""
from __future__ import annotations

from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import sqlite3
import threading
from types import SimpleNamespace

import httpx
import pytest

from core.session_manager import SessionManager
from routes.chat_routes import _resolve_native_http_context_length
from src.agent_runtime.canonical_results import (
    EXECUTION_PATHS,
    UNKNOWN_EXECUTION_PATH,
    resolve_canonical_execution_attempted,
    resolve_canonical_execution_path,
)
from src.agent_runtime.journal import ActionReceipt
from src.model_context import DEFAULT_CONTEXT
from tests.test_hv2_active_runtime_qualification import (
    WAIT,
    _all_tool_events,
    _build_env,
    _login,
    _post_chat_stream,
    _seed_instance,
    _uvicorn_server,
)


def test_execution_accounting_contract_and_untrusted_override_immunity():
    assert EXECUTION_PATHS == frozenset({"legacy", "compatibility", "native", "durable_native"})
    hook = object()

    # 1. Proposed operation (never dispatched)
    proposed = ActionReceipt(
        action_id="a-prop",
        call_id="c-prop",
        proposed_tool="get_workspace",
        proposed_arguments="{}",
        transitions=[{"sequence": 0, "stage": "proposed"}],
    )
    assert resolve_canonical_execution_path(proposed, None) == UNKNOWN_EXECUTION_PATH
    assert resolve_canonical_execution_attempted(proposed, None) is False
    assert resolve_canonical_execution_attempted(proposed, hook) is False

    # 2. Authorization denial (blocked before dispatch)
    denied = ActionReceipt(
        action_id="a-deny",
        call_id="c-deny",
        proposed_tool="create_document",
        proposed_arguments="{}",
        transitions=[
            {"sequence": 0, "stage": "proposed"},
            {"sequence": 1, "stage": "authorization_denied", "reason": "denied"},
        ],
        outcome={"exit_code": 1, "success": False, "authoritative": False, "blocked": True},
    )
    assert resolve_canonical_execution_path(denied, None) == "compatibility"
    assert resolve_canonical_execution_attempted(denied, None) is False
    assert resolve_canonical_execution_path(denied, hook) == UNKNOWN_EXECUTION_PATH
    assert resolve_canonical_execution_attempted(denied, hook) is False

    # 3. Pending approval (blocked before dispatch)
    pending_approval = ActionReceipt(
        action_id="a-appr",
        call_id="c-appr",
        proposed_tool="manage_tokens",
        proposed_arguments="{}",
        transitions=[{"sequence": 0, "stage": "proposed"}],
        outcome={"exit_code": 1, "success": False, "authoritative": False, "blocked": True},
    )
    assert resolve_canonical_execution_attempted(pending_approval, None) is False

    # 4. Dispatch rejected / forged execution_id without matching dispatched transition
    forged_id = ActionReceipt(
        action_id="a-forged",
        call_id="c-forged",
        proposed_tool="get_workspace",
        proposed_arguments="{}",
        execution_id="a-forged:execution:1",
        transitions=[{"sequence": 0, "stage": "proposed"}],
        outcome={"exit_code": 0, "success": True, "authoritative": True, "blocked": False},
    )
    assert resolve_canonical_execution_attempted(forged_id, None) is False

    # 5. Dispatch entered (in-flight or interrupted without outcome)
    entered = ActionReceipt(
        action_id="a-ent",
        call_id="c-ent",
        proposed_tool="get_workspace",
        proposed_arguments="{}",
        execution_id="a-ent:execution:1",
        operation_started=True,
        transitions=[
            {"sequence": 0, "stage": "proposed"},
            {"sequence": 1, "stage": "dispatched", "execution_id": "a-ent:execution:1"},
            {"sequence": 2, "stage": "operation_started", "backend": "fs"},
        ],
    )
    assert resolve_canonical_execution_attempted(entered, None) is True
    assert resolve_canonical_execution_path(entered, None) == UNKNOWN_EXECUTION_PATH

    # 6. Tool failure (dispatched, non-zero exit_code, not blocked)
    failed = ActionReceipt(
        action_id="a-fail",
        call_id="c-fail",
        proposed_tool="read_file",
        proposed_arguments='{"path":"missing.txt"}',
        execution_id="a-fail:execution:1",
        transitions=[
            {"sequence": 0, "stage": "proposed"},
            {"sequence": 1, "stage": "dispatched", "execution_id": "a-fail:execution:1"},
        ],
        outcome={"exit_code": 1, "success": False, "authoritative": True, "blocked": False},
    )
    assert resolve_canonical_execution_attempted(failed, None) is True

    # A resource can be rejected after the handler has entered. That denial
    # changes the outcome without changing whether dispatch occurred.
    failed.outcome['blocked'] = True
    assert resolve_canonical_execution_attempted(failed, None) is True
    assert resolve_canonical_execution_path(failed, None) == "compatibility"

    # 7. Successful compatibility execution
    compat_ok = ActionReceipt(
        action_id="a-ok",
        call_id="c-ok",
        proposed_tool="get_workspace",
        proposed_arguments="{}",
        execution_id="a-ok:execution:1",
        transitions=[
            {"sequence": 0, "stage": "proposed"},
            {"sequence": 1, "stage": "dispatched", "execution_id": "a-ok:execution:1"},
        ],
        outcome={"exit_code": 0, "success": True, "authoritative": True, "blocked": False},
    )
    assert resolve_canonical_execution_attempted(compat_ok, None) is True
    assert resolve_canonical_execution_path(compat_ok, None) == "compatibility"

    # 8. Durable native settlement
    settled_native = ActionReceipt(
        action_id="a-nat",
        call_id="c-nat",
        proposed_tool="create_document",
        proposed_arguments="{}",
        execution_id="a-nat:execution:1",
        execution_path="durable_native",
        transitions=[
            {"sequence": 0, "stage": "proposed"},
            {"sequence": 1, "stage": "dispatched", "execution_id": "a-nat:execution:1"},
        ],
        outcome={"exit_code": 0, "success": True, "authoritative": True, "blocked": False},
    )
    assert resolve_canonical_execution_attempted(settled_native, hook) is True
    assert resolve_canonical_execution_path(settled_native, hook) == "durable_native"

    # 9. Held native refused/unsettled -> unknown path, not attempted
    refused_native = ActionReceipt(
        action_id="a-ref",
        call_id="c-ref",
        proposed_tool="get_workspace",
        proposed_arguments="{}",
        execution_path="unknown",
        outcome={"exit_code": 1, "success": False, "authoritative": False, "blocked": True},
    )
    assert resolve_canonical_execution_path(refused_native, hook) == UNKNOWN_EXECUTION_PATH
    assert resolve_canonical_execution_attempted(refused_native, hook) is False

    # 10. Unknown / None action
    assert resolve_canonical_execution_path(None, None) == UNKNOWN_EXECUTION_PATH
    assert resolve_canonical_execution_attempted(None, None) is False


def test_resolve_native_http_context_length_variants(monkeypatch):
    sess = SimpleNamespace(endpoint_url="http://127.0.0.1:19999/v1", model="unknown-model")
    assert _resolve_native_http_context_length(sess) == DEFAULT_CONTEXT

    monkeypatch.setattr("src.model_context.get_context_length", lambda url, model: 30000)
    assert _resolve_native_http_context_length(sess) == 30000

    invalid_override = SimpleNamespace(
        endpoint_url="http://127.0.0.1:19999/v1",
        model="unknown-model",
        context_length_override="bad",
    )
    assert _resolve_native_http_context_length(invalid_override) == 30000

    negative_override = SimpleNamespace(
        endpoint_url="http://127.0.0.1:19999/v1",
        model="unknown-model",
        context_length_override=-5,
    )
    assert _resolve_native_http_context_length(negative_override) == 30000

    monkeypatch.setattr(
        "src.model_context.get_context_length",
        lambda url, model: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    assert _resolve_native_http_context_length(sess) == DEFAULT_CONTEXT


class _ObservabilityAndBudgetProvider:
    def __init__(self, *, context_window: int = 30000) -> None:
        outer = self
        self.context_window = context_window
        self.requests: list[dict] = []

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                return

            def do_GET(self):
                if self.path.rstrip("/") == "/v1/models":
                    payload = json.dumps({
                        "object": "list",
                        "data": [{
                            "id": "fixture-model",
                            "object": "model",
                            "context_length": outer.context_window,
                        }],
                    }).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_POST(self):
                length = int(self.headers.get("content-length") or 0)
                body = json.loads((self.rfile.read(length) if length > 0 else b"{}").decode("utf-8"))
                outer.requests.append(body)
                msgs = body.get("messages") or []
                has_tool = any(m.get("role") == "tool" for m in msgs)
                user_text = str(next((m.get("content") or "" for m in reversed(msgs) if m.get("role") == "user"), ""))
                chunks: list[dict]
                if not has_tool:
                    if "[case:legacy-ws]" in user_text or "[case:compat-ws]" in user_text:
                        tc = {"id": "call_ws", "type": "function", "function": {"name": "get_workspace", "arguments": "{}"}}
                    elif "[case:forced-legacy]" in user_text:
                        tc = {"id": "call_ws_forced", "type": "function", "function": {
                            "name": "web_search", "arguments": json.dumps({"query": "odysseus"}),
                        }}
                    elif "[case:compat-missing]" in user_text:
                        tc = {"id": "call_read_missing", "type": "function", "function": {
                            "name": "read_file", "arguments": json.dumps({"path": "does-not-exist-hv2.txt"}),
                        }}
                    elif "[case:compat-approval]" in user_text:
                        tc = {"id": "call_approval", "type": "function", "function": {
                            "name": "manage_tokens", "arguments": json.dumps({"action": "create", "name": "remed-tok"}),
                        }}
                    elif "[case:native-doc]" in user_text:
                        tc = {"id": "call_doc", "type": "function", "function": {
                            "name": "create_document",
                            "arguments": json.dumps({"title": "BudgetDoc", "content": "Body", "language": "markdown"}),
                        }}
                    elif "[case:held-ws]" in user_text:
                        tc = {"id": "call_held_ws", "type": "function", "function": {"name": "get_workspace", "arguments": "{}"}}
                    elif "[case:turn-" in user_text:
                        # The date may precede the text in the same user message.
                        reply = f"REPLY_TO:{user_text[user_text.index('[case:turn-'):].strip()}"
                        chunks = [
                            {"id": "c1", "choices": [{"index": 0, "delta": {"role": "assistant", "content": reply}, "finish_reason": None}]},
                            {"id": "c2", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 10, "completion_tokens": 4}},
                        ]
                        tc = None
                    else:
                        chunks = [
                            {"id": "c1", "choices": [{"index": 0, "delta": {"role": "assistant", "content": "BUDGET_OK"}, "finish_reason": None}]},
                            {"id": "c2", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 10, "completion_tokens": 2}},
                        ]
                        tc = None
                    if tc is not None:
                        chunks = [
                            {"id": "c1", "choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [{"index": 0, **tc}]}, "finish_reason": None}]},
                            {"id": "c2", "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 10, "completion_tokens": 5}},
                        ]
                else:
                    chunks = [
                        {"id": "c3", "choices": [{"index": 0, "delta": {"role": "assistant", "content": "TOOL_DONE"}, "finish_reason": None}]},
                        {"id": "c4", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 12, "completion_tokens": 3}},
                    ]
                payload = b"".join(f"data: {json.dumps(c)}\n\n".encode() for c in chunks) + b"data: [DONE]\n\n"
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}/v1"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def test_live_execution_path_attribution_matrix(tmp_path):
    provider = _ObservabilityAndBudgetProvider(context_window=30000)
    try:
        ws = tmp_path / "ws"
        ws.mkdir()

        # 2. Canonical compatibility: get_workspace, failed read_file, approval proposal + continuation,
        #    and forced-tool legacy fallback.
        compat_dir = tmp_path / "compat"
        compat_env = _build_env(compat_dir, activate=True, native_http=False, held_native=False)
        _seed_instance(compat_dir, provider.base_url, env=compat_env)
        with _uvicorn_server(compat_dir, compat_env, provider_ports=(provider.port,)) as (base_url, _p, _l):
            with httpx.Client(timeout=20.0) as client:
                _login(client, base_url, "alice", "AlicePassword123!")

                # 2a. Canonical compatibility get_workspace
                status, events, raw = _post_chat_stream(client, base_url, {
                    "message": "[case:compat-ws] check workspace",
                    "session": "s-alice",
                    "mode": "agent",
                    "workspace": str(ws),
                })
                assert status == 200, raw
                ws_outs = [e for e in events if isinstance(e, dict) and e.get("type") == "tool_output"]
                assert ws_outs and ws_outs[0].get("execution_path") == "compatibility", ws_outs
                assert ws_outs[0].get("execution_attempted") is True, ws_outs

                # 2b. Failed operation (missing file -> exit_code == 1) was attempted on compatibility path
                status, events, raw = _post_chat_stream(client, base_url, {
                    "message": "[case:compat-missing] read missing file",
                    "session": "s-alice",
                    "mode": "agent",
                    "workspace": str(ws),
                })
                assert status == 200, raw
                fail_outs = [e for e in events if isinstance(e, dict) and e.get("type") == "tool_output"]
                assert fail_outs and fail_outs[0].get("execution_path") == "compatibility", fail_outs
                assert fail_outs[0].get("execution_attempted") is True, fail_outs
                assert fail_outs[0].get("exit_code") == 1, fail_outs

                # 2c. Exact approval proposal (blocked=True -> execution_attempted=False)
                #     + continuation (round=0, approved=True -> execution_attempted=True)
                status, events, raw = _post_chat_stream(client, base_url, {
                    "message": "Review my API tokens for me [case:compat-approval]",
                    "session": "s-alice",
                    "mode": "agent",
                    "workspace": str(ws),
                })
                assert status == 200, raw
                ask_events = [e for e in events if isinstance(e, dict) and e.get("type") == "ask_user"]
                assert ask_events, events
                approval_id = ask_events[0]["data"]["approval_id"]
                prop_outs = [e for e in events if isinstance(e, dict) and e.get("type") == "tool_output"]
                assert prop_outs and prop_outs[0].get("execution_path") == "compatibility", prop_outs
                assert prop_outs[0].get("blocked") is True, prop_outs
                assert prop_outs[0].get("execution_attempted") is False, prop_outs

                status, events_app, raw_app = _post_chat_stream(client, base_url, {
                    "message": "",
                    "session": "s-alice",
                    "mode": "agent",
                    "workspace": str(ws),
                    "tool_approval_id": approval_id,
                    "tool_approval_decision": "approve",
                })
                assert status == 200, raw_app
                app_outs = [e for e in events_app if isinstance(e, dict) and e.get("type") == "tool_output"]
                assert app_outs and app_outs[0].get("approved") is True, app_outs
                assert app_outs[0].get("round") == 0, app_outs
                assert app_outs[0].get("execution_path") == "compatibility", app_outs
                assert app_outs[0].get("execution_attempted") is True, app_outs

        persisted_compat = _all_tool_events(compat_dir / "app.db", "s-alice")
        assert any(
            ev.get("tool") == "get_workspace"
            and ev.get("execution_path") == "compatibility"
            and ev.get("execution_attempted") is True
            for ev in persisted_compat
        ), persisted_compat
        assert any(
            ev.get("tool") == "manage_tokens"
            and not ev.get("approved")
            and ev.get("execution_attempted") is False
            for ev in persisted_compat
        ), persisted_compat
        assert any(
            ev.get("approved") is True
            and ev.get("execution_path") == "compatibility"
            and ev.get("execution_attempted") is True
            for ev in persisted_compat
        ), persisted_compat

        # 3. Held native: create_document -> durable_native + execution_attempted=True;
        #    unsupported get_workspace -> fails closed with no tool_output
        native_dir = tmp_path / "native"
        native_env = _build_env(native_dir, activate=True, native_http=True, held_native=True)
        _seed_instance(native_dir, provider.base_url, env=native_env)
        with _uvicorn_server(native_dir, native_env, provider_ports=(provider.port,)) as (base_url, _p, _l):
            with httpx.Client(timeout=20.0) as client:
                _login(client, base_url, "alice", "AlicePassword123!")
                status, events_nat, raw_nat = _post_chat_stream(client, base_url, {
                    "message": "[case:native-doc] create document",
                    "session": "s-alice",
                    "mode": "agent",
                })
                assert status == 200, raw_nat
                nat_outs = [e for e in events_nat if isinstance(e, dict) and e.get("type") == "tool_output"]
                assert nat_outs and nat_outs[0].get("execution_path") == "durable_native", nat_outs
                assert nat_outs[0].get("execution_attempted") is True, nat_outs

                status, events_held_ws, raw_held_ws = _post_chat_stream(client, base_url, {
                    "message": "[case:held-ws] check workspace",
                    "session": "s-alice-2",
                    "mode": "agent",
                })
                assert status == 200, raw_held_ws
                held_ws_outs = [e for e in events_held_ws if isinstance(e, dict) and e.get("type") == "tool_output"]
                assert not held_ws_outs, held_ws_outs
                assert "durable_dispatch_unavailable" in raw_held_ws or '"status":502' in raw_held_ws, raw_held_ws
        with closing(sqlite3.connect(native_dir / "app.db", timeout=WAIT)) as conn:
            ops_count = conn.execute("SELECT COUNT(*) FROM b2_operations").fetchone()[0]
        assert ops_count == 1, ops_count
    finally:
        provider.close()


def test_live_history_within_budget_and_oversized_trimming(tmp_path):
    """Verify scenarios A (within budget), B (oversized trimming), and E (no current-message duplication)
    on both held-native HTTP and canonical compatibility paths."""
    provider = _ObservabilityAndBudgetProvider(context_window=30000)
    try:
        ws = tmp_path / "ws"
        ws.mkdir()

        for label, native_http in [("native", True), ("compat", False)]:
            # Scenario A: 10 distinguishable turns comfortably within 30,000-token budget
            provider.requests.clear()
            within_dir = tmp_path / f"{label}_within"
            env = _build_env(within_dir, activate=True, native_http=native_http, held_native=native_http)
            _seed_instance(within_dir, provider.base_url, env=env)
            with closing(sqlite3.connect(within_dir / "app.db", timeout=WAIT)) as conn:
                conn.execute(
                    "UPDATE sessions SET max_tokens_override=4000, temperature_override=1.0 WHERE id='s-alice'"
                )
                filler = "word " * 200  # ~200 tokens per message (~2000 total << 25000 budget)
                for idx in range(10):
                    role = "user" if idx % 2 == 0 else "assistant"
                    conn.execute(
                        "INSERT INTO chat_messages (id, session_id, role, content, timestamp) "
                        "VALUES (?, ?, ?, ?, datetime('now', ?))",
                        (f"msg-w-{label}-{idx}", "s-alice", role, f"WITHIN_MARKER_{idx} {filler}", f"-{20 - idx} seconds"),
                    )
                conn.commit()

            with _uvicorn_server(within_dir, env, provider_ports=(provider.port,)) as (base_url, _p, _l):
                with httpx.Client(timeout=20.0) as client:
                    _login(client, base_url, "alice", "AlicePassword123!")
                    payload = {
                        "message": "CURRENT_WITHIN_PROMPT",
                        "session": "s-alice",
                        "mode": "agent",
                    }
                    if not native_http:
                        payload["workspace"] = str(ws)
                    status, events, raw = _post_chat_stream(client, base_url, payload)
                    assert status == 200 and "[DONE]" in events and "BUDGET_OK" in raw, raw

            assert provider.requests, provider.requests
            req = provider.requests[-1]
            assert req.get("max_tokens") == 4000, req
            assert req.get("temperature") == 1.0, req
            forwarded_msgs = req.get("messages") or []
            joined = "\n".join(str(m.get("content") or "") for m in forwarded_msgs)
            # All 10 historical markers retained in exact ascending order
            positions = [joined.index(f"WITHIN_MARKER_{idx}") for idx in range(10)]
            assert positions == sorted(positions), (label, positions)
            # Current user message appears exactly once and after the last historical turn
            current_occurrences = [
                m for m in forwarded_msgs
                if m.get("role") == "user" and "CURRENT_WITHIN_PROMPT" in str(m.get("content") or "")
            ]
            assert len(current_occurrences) == 1, (label, current_occurrences)
            assert joined.index("CURRENT_WITHIN_PROMPT") > positions[-1], label

            # Scenario B: 10 oversized turns (~35,000 tokens > 30,000 context - 4,000 max_tokens)
            provider.requests.clear()
            over_dir = tmp_path / f"{label}_over"
            env_over = _build_env(over_dir, activate=True, native_http=native_http, held_native=native_http)
            _seed_instance(over_dir, provider.base_url, env=env_over)
            with closing(sqlite3.connect(over_dir / "app.db", timeout=WAIT)) as conn:
                conn.execute(
                    "UPDATE sessions SET max_tokens_override=4000, temperature_override=1.0 WHERE id='s-alice'"
                )
                big_filler = "token " * 3500  # ~3500 tokens per message
                for idx in range(10):
                    role = "user" if idx % 2 == 0 else "assistant"
                    conn.execute(
                        "INSERT INTO chat_messages (id, session_id, role, content, timestamp) "
                        "VALUES (?, ?, ?, ?, datetime('now', ?))",
                        (f"msg-o-{label}-{idx}", "s-alice", role, f"OVER_MARKER_{idx} {big_filler}", f"-{20 - idx} seconds"),
                    )
                conn.commit()

            with _uvicorn_server(over_dir, env_over, provider_ports=(provider.port,)) as (base_url, _p, _l):
                with httpx.Client(timeout=20.0) as client:
                    _login(client, base_url, "alice", "AlicePassword123!")
                    payload = {
                        "message": "CURRENT_OVER_PROMPT",
                        "session": "s-alice",
                        "mode": "agent",
                    }
                    if not native_http:
                        payload["workspace"] = str(ws)
                    status, events, raw = _post_chat_stream(client, base_url, payload)
                    assert status == 200 and "[DONE]" in events and "BUDGET_OK" in raw, raw

            assert provider.requests, provider.requests
            req = provider.requests[-1]
            assert req.get("max_tokens") == 4000, req
            assert req.get("temperature") == 1.0, req
            forwarded_msgs = req.get("messages") or []
            joined = "\n".join(str(m.get("content") or "") for m in forwarded_msgs)
            retained = [idx for idx in range(10) if f"OVER_MARKER_{idx}" in joined]
            # Recent history MUST be retained (never discarded) while oldest turn is trimmed
            assert 9 in retained and 8 in retained, (label, retained)
            assert 0 not in retained, (label, retained)
            assert len(retained) < 10, (label, retained)
            # Current request appears exactly once
            current_over = [
                m for m in forwarded_msgs
                if m.get("role") == "user" and "CURRENT_OVER_PROMPT" in str(m.get("content") or "")
            ]
            assert len(current_over) == 1, (label, current_over)
            total_chars = sum(len(str(m.get("content") or "")) for m in forwarded_msgs)
            assert total_chars < 110000, (label, total_chars)
    finally:
        provider.close()


def test_live_multiturn_continuity_and_session_isolation(tmp_path):
    """Verify scenarios C (live multi-turn continuity) and D (cross-session/cross-owner isolation)."""
    provider = _ObservabilityAndBudgetProvider(context_window=30000)
    try:
        ws = tmp_path / "ws"
        ws.mkdir()

        for label, native_http in [("native", True), ("compat", False)]:
            provider.requests.clear()
            data_dir = tmp_path / f"{label}_multi"
            env = _build_env(data_dir, activate=True, native_http=native_http, held_native=native_http)
            _seed_instance(data_dir, provider.base_url, env=env)
            # Seed unrelated session (same owner) and another owner's session
            with closing(sqlite3.connect(data_dir / "app.db", timeout=WAIT)) as conn:
                conn.execute(
                    "INSERT INTO chat_messages (id, session_id, role, content, timestamp) "
                    "VALUES ('other-s-msg', 's-alice-2', 'user', 'SECRET_OTHER_SESSION_MARKER', datetime('now', '-5 seconds'))"
                )
                conn.execute(
                    "INSERT INTO chat_messages (id, session_id, role, content, timestamp) "
                    "VALUES ('bob-s-msg', 's-bob', 'user', 'SECRET_BOB_OWNER_MARKER', datetime('now', '-5 seconds'))"
                )
                conn.commit()

            with _uvicorn_server(data_dir, env, provider_ports=(provider.port,)) as (base_url, _p, _l):
                with httpx.Client(timeout=20.0) as client:
                    _login(client, base_url, "alice", "AlicePassword123!")

                    def send_turn(text: str):
                        payload = {"message": text, "session": "s-alice", "mode": "agent"}
                        if not native_http:
                            payload["workspace"] = str(ws)
                        status, events, raw = _post_chat_stream(client, base_url, payload)
                        assert status == 200 and "[DONE]" in events, raw
                        return raw

                    # Turn 1
                    raw1 = send_turn("[case:turn-1] ALPHA_FACT")
                    assert "REPLY_TO:[case:turn-1] ALPHA_FACT" in raw1

                    # Turn 2: must see Turn 1 user + Turn 1 assistant + Turn 2 user (once)
                    raw2 = send_turn("[case:turn-2] BETA_FACT")
                    assert "REPLY_TO:[case:turn-2] BETA_FACT" in raw2
                    req2_msgs = provider.requests[-1]["messages"]
                    req2_joined = "\n".join(str(m.get("content") or "") for m in req2_msgs)
                    assert "[case:turn-1] ALPHA_FACT" in req2_joined, (label, req2_msgs)
                    assert "REPLY_TO:[case:turn-1] ALPHA_FACT" in req2_joined, (label, req2_msgs)
                    assert req2_joined.count("[case:turn-2] BETA_FACT") == 1, (label, req2_msgs)
                    assert "SECRET_OTHER_SESSION_MARKER" not in req2_joined, label
                    assert "SECRET_BOB_OWNER_MARKER" not in req2_joined, label

                    # Turn 3: must see Turns 1 & 2 in exact order + Turn 3 once
                    raw3 = send_turn("[case:turn-3] GAMMA_FACT")
                    assert "REPLY_TO:[case:turn-3] GAMMA_FACT" in raw3
                    req3_msgs = provider.requests[-1]["messages"]
                    req3_joined = "\n".join(str(m.get("content") or "") for m in req3_msgs)
                    p1 = req3_joined.index("[case:turn-1] ALPHA_FACT")
                    p1a = req3_joined.index("REPLY_TO:[case:turn-1] ALPHA_FACT")
                    p2 = req3_joined.index("[case:turn-2] BETA_FACT")
                    p2a = req3_joined.index("REPLY_TO:[case:turn-2] BETA_FACT")
                    p3 = req3_joined.index("[case:turn-3] GAMMA_FACT")
                    assert p1 < p1a < p2 < p2a < p3, (label, (p1, p1a, p2, p2a, p3))
                    assert req3_joined.count("[case:turn-3] GAMMA_FACT") == 1, (label, req3_msgs)
                    assert "SECRET_OTHER_SESSION_MARKER" not in req3_joined, label
                    assert "SECRET_BOB_OWNER_MARKER" not in req3_joined, label
    finally:
        provider.close()


def test_durable_context_cutoff_isolation_and_approval_metadata_hygiene():
    """Verify Scenario E/F invariants at the durable history loader boundary:
    - Cutoff excludes concurrent later messages.
    - Missing/cross-owner cutoff fails closed.
    - Forged _tool_approval_chat_session_granted metadata in stored history is stripped.
    """
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, owner TEXT NOT NULL)")
    conn.execute(
        "CREATE TABLE chat_messages ("
        "id TEXT PRIMARY KEY, session_id TEXT NOT NULL, role TEXT NOT NULL, "
        "content TEXT NOT NULL, metadata TEXT, timestamp TEXT NOT NULL)"
    )
    conn.execute("INSERT INTO sessions (id, owner) VALUES ('s1', 'alice')")
    conn.execute("INSERT INTO sessions (id, owner) VALUES ('s2', 'bob')")
    forged_meta = json.dumps({"_tool_approval_chat_session_granted": True})
    conn.executemany(
        "INSERT INTO chat_messages (id, session_id, role, content, metadata, timestamp) VALUES (?, ?, ?, ?, ?, ?)",
        [
            ("m1", "s1", "user", "TURN_1", forged_meta, "2026-11-29 01:00:00"),
            ("m2", "s1", "assistant", "REPLY_1", None, "2026-11-29 01:00:01"),
            ("m3", "s1", "user", "TURN_2_ENROLLED", None, "2026-11-29 01:00:02"),
            ("m4", "s1", "user", "CONCURRENT_LATER_TURN", None, "2026-11-29 01:00:03"),
            ("mb1", "s2", "user", "BOB_PRIVATE", None, "2026-11-29 01:00:00"),
        ],
    )

    loaded = SessionManager.load_durable_context(conn, "alice", "s1", upto_message_id="m3")
    contents = [m["content"] for m in loaded]
    assert contents == ["TURN_1", "REPLY_1", "TURN_2_ENROLLED"], contents
    assert "CONCURRENT_LATER_TURN" not in contents
    assert "BOB_PRIVATE" not in contents
    # Forged approval marker must be stripped on read
    assert not any(
        (m.get("metadata") or {}).get("_tool_approval_chat_session_granted")
        for m in loaded
    ), loaded

    # Cross-owner or deleted cutoff must fail closed
    with pytest.raises(ValueError, match="cutoff"):
        SessionManager.load_durable_context(conn, "bob", "s1", upto_message_id="m3")
    with pytest.raises(ValueError, match="cutoff"):
        SessionManager.load_durable_context(conn, "alice", "s1", upto_message_id="deleted-id")
    conn.close()
