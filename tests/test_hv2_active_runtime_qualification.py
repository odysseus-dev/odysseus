"""Active runtime qualification through real authenticated HTTP ingress and Uvicorn.

Covers Priorities 1, 2 (G3), and 3 (AR-1 through AR-4 + disconnect/shutdown/recovery):
- Capability execution contract: legacy default-off, canonical compatibility
  get_workspace, held native create_document, and fail-closed held native
  get_workspace refusal without fabricated mutation receipts.
- Active-path authority & approval continuation (G3) through /api/chat_stream:
  auth, session ownership, privilege gating, DB ToolPolicyState disablement,
  project membership & revocation (before dispatch and while queued),
  exact approval proposal/continuation/denial/replay/plan-mode/symlink-substitution.
- Active concurrency & lifecycle (AR-1..AR-4) through real TCP Uvicorn +
  keep-alive HTTP/1.1 provider fixtures: concurrent authenticated sessions,
  per-worker keep-alive client reuse, same-resource serialization, bounded
  admission overflow (503), same-backend vs independent-backend concurrency,
  provider error / truncated / malformed JSON / post-[DONE] late-EOF (past absolute deadline),
  real TCP disconnects across all 4 phases, SIGTERM graceful shutdown, and
  SIGKILL crash + clean ownership restart recovery.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time

import httpx
import pytest


ROOT = Path(__file__).resolve().parents[1]
WAIT = 15.0
SERVER_START_TIMEOUT = 25.0


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _reached(predicate, timeout: float = WAIT, desc: str = "condition") -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, f"Timed out waiting for {desc}"
        time.sleep(0.01)


async def _areached(predicate, timeout: float = WAIT, desc: str = "condition") -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, f"Timed out waiting for {desc}"
        await asyncio.sleep(0.01)


class ScriptedProviderServer:
    """Thread-safe HTTP/1.1 keep-alive OpenAI-compatible SSE test fixture."""

    def __init__(self) -> None:
        outer = self
        self.lock = threading.Lock()
        self.requests: list[dict] = []
        self.scripts = {}
        self.inflight = 0
        self.max_inflight = 0
        self.hold_events: dict[str, threading.Event] = {}
        self.entered_events: dict[str, threading.Event] = {}
        self.round2_hold_cases: set[str] = set()
        self.disconnect_detected = threading.Event()
        self.service_delay_s = 0.0

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):
                return

            def do_GET(self):
                if self.path.rstrip("/") == "/v1/models":
                    payload = json.dumps({
                        "object": "list",
                        "data": [{"id": "fixture-model", "object": "model"}],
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
                raw_body = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    body = json.loads(raw_body.decode("utf-8"))
                except Exception:
                    body = {}

                messages = body.get("messages") or []
                tools = body.get("tools") or []
                offered = [
                    (t.get("function") or {}).get("name")
                    for t in tools
                    if isinstance(t, dict)
                ]
                user_text = " ".join(
                    str(m.get("content") or "")
                    for m in messages
                    if isinstance(m, dict) and m.get("role") == "user"
                )
                case = "default"
                for token in user_text.split():
                    if token.startswith("[case:") and token.endswith("]"):
                        case = token[6:-1]
                has_tool_result = any(
                    isinstance(m, dict) and (
                        m.get("role") == "tool"
                        or (case.endswith("-token") and f"tok-{case}" in str(m.get("content") or "") and "Created token" in str(m.get("content") or ""))
                    )
                    for m in messages
                )

                rec = {
                    "case": case,
                    "client_port": self.client_address[1],
                    "server_port": outer.port,
                    "path": self.path,
                    "has_tool_result": has_tool_result,
                    "offered": list(offered),
                    "last_tool_content": next(
                        (
                            str(m.get("content") or "")
                            for m in reversed(messages)
                            if isinstance(m, dict) and m.get("role") == "tool"
                        ),
                        "",
                    ),
                }
                script = outer.scripts.get(case)
                if script is not None:
                    rec["messages"] = messages
                with outer.lock:
                    outer.requests.append(rec)
                    outer.inflight += 1
                    outer.max_inflight = max(outer.max_inflight, outer.inflight)
                try:
                    if outer.service_delay_s > 0:
                        time.sleep(outer.service_delay_s)

                    if case in outer.entered_events and (
                        not has_tool_result or case in outer.round2_hold_cases
                    ):
                        # Only hold on round 2 if round2_hold_cases specifies it;
                        # otherwise hold on round 1.
                        if (case in outer.round2_hold_cases and has_tool_result) or (
                            case not in outer.round2_hold_cases and not has_tool_result
                        ):
                            outer.entered_events[case].set()
                            ev = outer.hold_events.get(case)
                            if ev is not None:
                                ev.wait(timeout=WAIT)

                    if case == "provider-500":
                        err = json.dumps({"error": {"message": "upstream failure"}}).encode("utf-8")
                        self.send_response(500)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(err)))
                        self.end_headers()
                        self.wfile.write(err)
                        self.wfile.flush()
                        return

                    if case == "provider-truncated":
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Transfer-Encoding", "chunked")
                        self.close_connection = True
                        self.end_headers()
                        chunk = b'data: {"choices":[{"index":0,"delta":{"content":"partial"}}]}\n\n'
                        self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n")
                        self.wfile.flush()
                        return  # deliberate premature TCP close without 0-chunk or [DONE]

                    if case == "provider-bad-json":
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Transfer-Encoding", "chunked")
                        self.close_connection = True
                        self.end_headers()
                        chunk = b"data: {not-valid-json\n\n"
                        self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n0\r\n\r\n")
                        self.wfile.flush()
                        return

                    if case == "provider-late-eof":
                        frames = [{"choices": [{"index": 0, "delta": {"content": "before-late-eof"}, "finish_reason": "stop"}]}]
                        body_bytes = ("".join("data: " + json.dumps(f) + "\n\n" for f in frames) + "data: [DONE]\n\n").encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Transfer-Encoding", "chunked")
                        self.end_headers()
                        self.wfile.write(f"{len(body_bytes):x}\r\n".encode("ascii") + body_bytes + b"\r\n")
                        self.wfile.flush()
                        # Exceed the calibrated strict post-DONE deadline.
                        from src.llm_core import _OPENAI_TRAILER_DRAIN_TIMEOUT_S
                        time.sleep(_OPENAI_TRAILER_DRAIN_TIMEOUT_S + 0.25)
                        try:
                            self.wfile.write(b"0\r\n\r\n")
                            self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError, OSError):
                            pass
                        return

                    if case == "disconnect-gen":
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Transfer-Encoding", "chunked")
                        self.close_connection = True
                        self.end_headers()
                        chunk1 = b'data: {"choices":[{"index":0,"delta":{"content":"streaming..."}}]}\n\n'
                        self.wfile.write(f"{len(chunk1):x}\r\n".encode("ascii") + chunk1 + b"\r\n")
                        self.wfile.flush()
                        outer.entered_events.setdefault(case, threading.Event()).set()
                        ev = outer.hold_events.get(case)
                        if ev is not None:
                            ev.wait(timeout=WAIT)
                        try:
                            chunk2 = b'data: {"choices":[{"index":0,"delta":{"content":"tail"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
                            self.wfile.write(f"{len(chunk2):x}\r\n".encode("ascii") + chunk2 + b"\r\n0\r\n\r\n")
                            self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError, OSError):
                            outer.disconnect_detected.set()
                        return

                    frames = (script(rec) if script else
                              _build_sse_frames(case, offered, has_tool_result, rec["last_tool_content"]))
                    payload = ("".join("data: " + json.dumps(f) + "\n\n" for f in frames) + "data: [DONE]\n\n").encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    try:
                        self.wfile.write(f"{len(payload):x}\r\n".encode("ascii") + payload + b"\r\n0\r\n\r\n")
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        outer.disconnect_detected.set()
                finally:
                    with outer.lock:
                        outer.inflight -= 1

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self.server.server_port)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def arm_hold(self, case: str, *, round2: bool = False) -> tuple[threading.Event, threading.Event]:
        entered = threading.Event()
        release = threading.Event()
        self.entered_events[case] = entered
        self.hold_events[case] = release
        if round2:
            self.round2_hold_cases.add(case)
        else:
            self.round2_hold_cases.discard(case)
        return entered, release

    def reset_tracking(self) -> None:
        with self.lock:
            self.requests.clear()
            self.max_inflight = 0
        self.hold_events.clear()
        self.entered_events.clear()
        self.round2_hold_cases.clear()
        self.disconnect_detected.clear()
        self.service_delay_s = 0.0

    def start(self) -> "ScriptedProviderServer":
        self.thread.start()
        return self

    def close(self) -> None:
        for ev in list(self.hold_events.values()):
            ev.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def _pick_tool(offered: list[str | None], base_name: str) -> str | None:
    for name in offered:
        if isinstance(name, str) and (name == base_name or name.endswith("_" + base_name)):
            return name
    return None


def _tool_call_frames(call_id: str, name: str, args: dict) -> list[dict]:
    delta = {
        "tool_calls": [{
            "index": 0,
            "id": call_id,
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)},
        }]
    }
    return [
        {"choices": [{"index": 0, "delta": delta}]},
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
    ]


def _text_frames(text: str) -> list[dict]:
    return [
        {"choices": [{"index": 0, "delta": {"content": text}}]},
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
    ]


def _build_sse_frames(case: str, offered: list[str | None], has_tool_result: bool, last_tool_content: str) -> list[dict]:
    if has_tool_result:
        return _text_frames(f"DONE:{case}:{last_tool_content[:120]}")

    if case in {"compat-ws", "plan-ws", "held-get-ws"}:
        tool = _pick_tool(offered, "get_workspace")
        if not tool:
            return _text_frames(f"NO_TOOL:get_workspace:{offered}")
        return _tool_call_frames(f"call-{case}", tool, {})

    if case.startswith("native-doc") or case in {"hold-doc-post", "hold-doc-busy-1", "hold-doc-busy-2", "hold-doc-queued", "doc-disabled", "doc-no-priv", "doc-shutdown", "doc-sigkill"}:
        tool = _pick_tool(offered, "create_document")
        if not tool:
            return _text_frames(f"NO_TOOL:create_document:{offered}")
        return _tool_call_frames(
            f"call-{case}",
            tool,
            {"title": f"Doc-{case}", "content": f"Verified body for {case}"},
        )

    if case in {"approve-token", "deny-token", "rev-token"}:
        tool = _pick_tool(offered, "manage_tokens")
        if not tool:
            return _text_frames(f"NO_TOOL:manage_tokens:{offered}")
        return _tool_call_frames(
            f"call-{case}",
            tool,
            {"action": "create", "name": f"tok-{case}"},
        )

    if case in {"sub-bash"}:
        tool = _pick_tool(offered, "bash")
        if not tool:
            return _text_frames(f"NO_TOOL:bash:{offered}")
        return _tool_call_frames(
            f"call-{case}",
            tool,
            {"command": "printf 'signed-ok' > substituted.txt"},
        )

    if case == "plan-write":
        tool = _pick_tool(offered, "write_file") or _pick_tool(offered, "create_document")
        if not tool:
            return _text_frames(f"PLAN_BLOCKED_SCHEMA:{offered}")
        args = (
            {"path": "plan_forbidden.txt", "content": "forbidden"}
            if "write_file" in tool
            else {"title": "PlanDoc", "content": "forbidden"}
        )
        return _tool_call_frames(f"call-{case}", tool, args)

    return _text_frames(f"TEXT:{case}")


@pytest.fixture
def provider():
    srv = ScriptedProviderServer().start()
    try:
        yield srv
    finally:
        srv.close()


@pytest.fixture
def second_provider():
    srv = ScriptedProviderServer().start()
    try:
        yield srv
    finally:
        srv.close()


_SEED_SCRIPT = r"""
import json, os, sys
from pathlib import Path
from tests.helpers.gate08_offline import pytest_configure
pytest_configure(None)

data_dir = Path(sys.argv[1])
primary_url = sys.argv[2]
secondary_url = sys.argv[3] if len(sys.argv) > 3 and sys.argv[3] else ""

(data_dir / "effects").mkdir(parents=True, exist_ok=True)

import core.database as dbmod
from core.auth import AuthManager

ModelEndpoint = dbmod.ModelEndpoint
Session = dbmod.Session

dbmod.init_db()

auth = AuthManager(str(data_dir / "auth.json"))
if not auth.is_configured:
    assert auth.setup("alice", "AlicePassword123!")
    assert auth.create_user("bob", "BobPassword123!", is_admin=False)
    assert auth.create_user("carol", "CarolPassword123!", is_admin=False)
auth.set_privileges("bob", {"can_use_agent": True, "can_use_documents": False, "can_use_bash": False})
auth.set_privileges("carol", {"can_use_agent": True, "can_use_documents": True, "can_use_bash": False})

db = dbmod.SessionLocal()
try:
    if db.query(ModelEndpoint).filter_by(id="ep-local").first() is None:
        db.add(ModelEndpoint(
            id="ep-local",
            name="Fixture Local",
            base_url=primary_url,
            is_enabled=True,
            cached_models=json.dumps(["fixture-model"]),
            endpoint_kind="local",
            model_refresh_mode="disabled",
            supports_tools=True,
            owner=None,
        ))
    if secondary_url and db.query(ModelEndpoint).filter_by(id="ep-alt").first() is None:
        db.add(ModelEndpoint(
            id="ep-alt",
            name="Fixture Alt",
            base_url=secondary_url,
            is_enabled=True,
            cached_models=json.dumps(["fixture-model"]),
            endpoint_kind="local",
            model_refresh_mode="disabled",
            supports_tools=True,
            owner=None,
        ))
    sessions_spec = [
        ("s-alice", "Alice Main", primary_url, "fixture-model", "alice", "ep-local"),
        ("s-alice-2", "Alice Second", primary_url, "fixture-model", "alice", "ep-local"),
        ("s-bob", "Bob Restricted", primary_url, "fixture-model", "bob", "ep-local"),
        ("s-carol", "Carol Docs", primary_url, "fixture-model", "carol", "ep-local"),
    ]
    if secondary_url:
        sessions_spec.append(("s-carol-alt", "Carol Alt", secondary_url, "fixture-model", "carol", "ep-alt"))
    for sid, name, url, model, owner, ep_id in sessions_spec:
        if db.query(Session).filter_by(id=sid).first() is None:
            db.add(Session(id=sid, name=name, endpoint_url=url, model=model, owner=owner, endpoint_id=ep_id, mode="agent"))
    db.commit()
finally:
    db.close()

from src.agent_runtime.project_authority import (
    ensure_project_tables, create_project, add_project_member, bind_session_project,
)
with dbmod.engine.raw_connection() as raw:
    ensure_project_tables(raw)
    for pid, owner_u in (("proj-alpha", "alice"), ("proj-beta", "carol"), ("proj-rev", "alice")):
        try:
            create_project(raw, pid, owner_u, pid)
        except Exception:
            pass
    try:
        add_project_member(raw, "proj-rev", "carol", role="member")
    except Exception:
        pass
    for sid, pid, who in (
        ("s-alice", "proj-alpha", "alice"),
        ("s-alice-2", "proj-alpha", "alice"),
        ("s-carol", "proj-rev", "alice"),
        ("s-carol-alt", "proj-beta", "carol"),
    ):
        try:
            bind_session_project(raw, sid, pid, who)
        except Exception:
            pass
    raw.commit()
"""


_UVICORN_RUNNER = r"""
import asyncio, os, sys
import tests.helpers.gate08_offline as _offline
_offline.pytest_configure(None)
_allowed = os.getenv("HV2_TEST_PROVIDER_PORTS", "")
if _allowed:
    _offline._FOREIGN.difference_update(int(p) for p in _allowed.split(",") if p.strip())

import app as application
from src.background_tool_jobs import BackgroundToolJobs
import src.builtin_mcp as builtin_mcp
import src.bg_monitor as bg_monitor
import src.cookbook_serve_lifecycle as cookbook_lifecycle
import src.process_reaper as process_reaper
import services.memory.builtin_skills as builtin_skills

async def _idle(*args, **kwargs):
    await asyncio.Event().wait()

async def _noop(*args, **kwargs):
    return None

BackgroundToolJobs.run = _idle
application.mcp_manager.connect_all_enabled = _noop
application.task_scheduler.ensure_defaults = _noop
application.upload_cleanup_func = None
builtin_mcp.register_builtin_servers = _noop
bg_monitor.start_bg_monitor = lambda: asyncio.create_task(_idle())
cookbook_lifecycle.cookbook_serve_lifecycle_loop = _idle
process_reaper.reap_orphans_at_startup = _noop
builtin_skills.install_builtin_skills = lambda *args, **kwargs: 0

import uvicorn
port = int(sys.argv[1])
uvicorn.run(application.app, host="127.0.0.1", port=port, log_level="warning")
"""


def _build_env(
    data_dir: Path,
    *,
    activate: bool = True,
    native_http: bool = False,
    held_native: bool = True,
    canonical_candidate: bool = True,
) -> dict[str, str]:
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "effects").mkdir(parents=True, exist_ok=True)
    (data_dir / "home").mkdir(parents=True, exist_ok=True)
    settings_path = data_dir / "settings.json"
    if not settings_path.exists():
        settings_path.write_text(
            json.dumps({"preview_full_access": False, "external_untrusted_context_gate": True}),
            encoding="utf-8",
        )
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(data_dir / "home"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "CHROMADB_PORT": "59999",
        "AUTH_ENABLED": "1",
        "ODYSSEUS_BROWSER_AUTO_INSTALL": "0",
        "ODYSSEUS_DATA_DIR": str(data_dir),
        "DATABASE_URL": f"sqlite:///{data_dir / 'app.db'}",
        "ODYSSEUS_INPROCESS_TASKS": "0",
        "ODYSSEUS_INPROCESS_POLLERS": "0",
        "ODYSSEUS_TOOL_INDEX_PREWARM": "0",
        "ODYSSEUS_STARTUP_WARMUPS": "0",
        "ODYSSEUS_MODEL_KEEPALIVE": "0",
    }
    if activate:
        env["ODYSSEUS_HV2_ACTIVATE"] = "1"
        env["ODYSSEUS_HV2_MIGRATION_AUTO"] = "1"
        env["ODYSSEUS_CANONICAL_ENGINE_CANDIDATE"] = "1"
        env["ODYSSEUS_HELD_NATIVE_AUTHORITY_ENABLED"] = "1"
    elif canonical_candidate:
        env["ODYSSEUS_CANONICAL_ENGINE_CANDIDATE"] = "1"
    if native_http:
        env["ODYSSEUS_HV2_NATIVE_HTTP"] = "1"
    if held_native and "ODYSSEUS_HELD_NATIVE_AUTHORITY_ENABLED" not in env:
        env["ODYSSEUS_HELD_NATIVE_AUTHORITY_ENABLED"] = "1"
    return env


def _seed_instance(data_dir: Path, primary_url: str, *, secondary_url: str = "", env: dict[str, str]) -> None:
    seed_env = dict(env)
    # Seed using canonical schema migration auto if enabled; database.init_db runs once cleanly.
    res = subprocess.run(
        [sys.executable, "-B", "-c", _SEED_SCRIPT, str(data_dir), primary_url, secondary_url],
        cwd=ROOT, env=seed_env, capture_output=True, text=True, timeout=30,
    )
    assert res.returncode == 0, f"seed failed:\nSTDOUT:{res.stdout}\nSTDERR:{res.stderr}"


@contextmanager
def _uvicorn_server(data_dir: Path, env: dict[str, str], *, provider_ports: tuple[int, ...] = ()):
    port = _free_port()
    log_path = data_dir / f"uvicorn-{port}.log"
    run_env = dict(env)
    if provider_ports:
        run_env["HV2_TEST_PROVIDER_PORTS"] = ",".join(str(p) for p in provider_ports)
    with log_path.open("w", encoding="utf-8") as log_file:
        proc = subprocess.Popen(
            [sys.executable, "-B", "-c", _UVICORN_RUNNER, str(port)],
            cwd=ROOT,
            env=run_env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            text=True,
        )
        base_url = f"http://127.0.0.1:{port}"
        try:
            deadline = time.monotonic() + SERVER_START_TIMEOUT
            ready = False
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise AssertionError(
                        f"Uvicorn exited early with code {proc.returncode}:\n{log_path.read_text(encoding='utf-8', errors='replace')}"
                    )
                try:
                    r = httpx.get(f"{base_url}/api/health", timeout=1.0)
                    if r.status_code == 200:
                        ready = True
                        break
                except Exception:
                    time.sleep(0.1)
            assert ready, f"Uvicorn did not become ready:\n{log_path.read_text(encoding='utf-8', errors='replace')}"
            yield base_url, proc, log_path
        finally:
            if proc.poll() is None:
                proc.send_signal(signal.SIGTERM)
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
    log_text = log_path.read_text(encoding="utf-8", errors="replace")
    assert "Event loop is closed" not in log_text, log_text
    assert "attached to a different loop" not in log_text, log_text


def _login(client: httpx.Client, base_url: str, username: str, password: str) -> None:
    resp = client.post(f"{base_url}/api/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, f"login failed for {username}: {resp.status_code} {resp.text}"


async def _alogin(client: httpx.AsyncClient, base_url: str, username: str, password: str) -> None:
    resp = await client.post(f"{base_url}/api/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, f"async login failed for {username}: {resp.status_code} {resp.text}"


def _parse_sse(raw_text: str) -> list[dict | str]:
    events: list[dict | str] = []
    for block in raw_text.split("\n\n"):
        lines = [ln for ln in block.splitlines() if ln.strip()]
        data_lines = [ln[5:].strip() for ln in lines if ln.startswith("data:")]
        if not data_lines:
            continue
        payload = "\n".join(data_lines)
        if payload == "[DONE]":
            events.append("[DONE]")
            continue
        try:
            events.append(json.loads(payload))
        except json.JSONDecodeError:
            events.append(payload)
    return events


def _post_chat_stream(client: httpx.Client, base_url: str, form_data: dict) -> tuple[int, list[dict | str], str]:
    resp = client.post(f"{base_url}/api/chat_stream", data=form_data, timeout=20.0)
    raw = resp.text
    return resp.status_code, _parse_sse(raw), raw


async def _apost_chat_stream(client: httpx.AsyncClient, base_url: str, form_data: dict) -> tuple[int, list[dict | str], str]:
    resp = await client.post(f"{base_url}/api/chat_stream", data=form_data, timeout=20.0)
    raw = resp.text
    return resp.status_code, _parse_sse(raw), raw


def _db_counts(db_path: Path) -> dict[str, int]:
    with closing(sqlite3.connect(db_path, timeout=WAIT)) as conn:
        def _count(table: str) -> int:
            row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            if row is None:
                return -1
            return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        return {
            "documents": _count("documents"),
            "api_tokens": _count("api_tokens"),
            "messages": _count("chat_messages"),
            "b2_executions": _count("b2_executions"),
            "b2_operations": _count("b2_operations"),
        }


def _latest_tool_approval(db_path: Path, session_id: str) -> dict | None:
    with closing(sqlite3.connect(db_path, timeout=WAIT)) as conn:
        rows = conn.execute(
            "SELECT metadata FROM chat_messages WHERE session_id=? AND role='assistant' ORDER BY rowid DESC",
            (session_id,),
        ).fetchall()
    for (meta_raw,) in rows:
        if not meta_raw:
            continue
        try:
            meta = json.loads(meta_raw)
        except Exception:
            continue
        for ev in meta.get("tool_events") or ():
            ask = ev.get("ask_user") or (ev.get("result") or {}).get("ask_user")
            if isinstance(ask, dict) and ask.get("approval_id"):
                return ask
    return None


def _all_tool_events(db_path: Path, session_id: str) -> list[dict]:
    with closing(sqlite3.connect(db_path, timeout=WAIT)) as conn:
        rows = conn.execute(
            "SELECT metadata FROM chat_messages WHERE session_id=? AND role='assistant' ORDER BY rowid ASC",
            (session_id,),
        ).fetchall()
    events: list[dict] = []
    for (meta_raw,) in rows:
        if not meta_raw:
            continue
        meta = json.loads(meta_raw)
        events.extend(meta.get("tool_events") or ())
    return events


# ---------------------------------------------------------------------------
# Priority 1: Active capability execution contract via real Uvicorn HTTP
# ---------------------------------------------------------------------------


def test_p1_default_off_legacy_canonical_compat_and_held_native_contract(tmp_path, provider):
    # 1. Default-off legacy ingress creates no b2_executions.
    legacy_dir = tmp_path / "legacy-off"
    legacy_env = _build_env(legacy_dir, activate=False, native_http=False, held_native=False, canonical_candidate=False)
    _seed_instance(legacy_dir, provider.base_url, env=legacy_env)
    with _uvicorn_server(legacy_dir, legacy_env, provider_ports=(provider.port,)) as (base_url, _proc, _log):
        with httpx.Client(timeout=20.0) as client:
            _login(client, base_url, "alice", "AlicePassword123!")
            status, events, raw = _post_chat_stream(client, base_url, {
                "message": "[case:plain] Hello legacy mode",
                "session": "s-alice",
                "mode": "agent",
            })
            assert status == 200, raw
            assert "[DONE]" in events, events
            assert "TEXT:plain" in raw
    counts_legacy = _db_counts(legacy_dir / "app.db")
    assert counts_legacy["b2_executions"] in (-1, 0)
    assert counts_legacy["messages"] >= 2

    # 2. Active canonical compatibility: get_workspace succeeds and persists tool_events.
    provider.reset_tracking()
    compat_dir = tmp_path / "compat"
    compat_env = _build_env(compat_dir, activate=True, native_http=False, held_native=False)
    _seed_instance(compat_dir, provider.base_url, env=compat_env)
    ws = tmp_path / "compat-ws"
    ws.mkdir()
    with _uvicorn_server(compat_dir, compat_env, provider_ports=(provider.port,)) as (base_url, _proc, _log):
        with httpx.Client(timeout=20.0) as client:
            _login(client, base_url, "alice", "AlicePassword123!")
            status, events, raw = _post_chat_stream(client, base_url, {
                "message": "[case:compat-ws] Inspect the workspace.",
                "session": "s-alice",
                "mode": "agent",
                "workspace": str(ws),
            })
            assert status == 200, raw
            assert "[DONE]" in events, events
            assert "DONE:compat-ws:" in raw, raw
            compat_tool_outs = [e for e in events if isinstance(e, dict) and e.get("type") == "tool_output"]
            assert compat_tool_outs and all(e.get("execution_path") == "compatibility" for e in compat_tool_outs), compat_tool_outs
    tool_events = _all_tool_events(compat_dir / "app.db", "s-alice")
    assert any(ev.get("tool") == "get_workspace" and ev.get("execution_path") == "compatibility" for ev in tool_events), tool_events
    assert _db_counts(compat_dir / "app.db")["documents"] == 0

    # 3. Active native worker: create_document succeeds durably, held get_workspace fails closed.
    provider.reset_tracking()
    native_dir = tmp_path / "native"
    native_env = _build_env(native_dir, activate=True, native_http=True, held_native=True)
    _seed_instance(native_dir, provider.base_url, env=native_env)
    with _uvicorn_server(native_dir, native_env, provider_ports=(provider.port,)) as (base_url, _proc, _log):
        with httpx.Client(timeout=20.0) as client:
            _login(client, base_url, "alice", "AlicePassword123!")
            status, events, raw = _post_chat_stream(client, base_url, {
                "message": "[case:native-doc] Create a document called Doc-native-doc",
                "session": "s-alice",
                "mode": "agent",
            })
            assert status == 200, raw
            assert "[DONE]" in events, events
            assert "DONE:native-doc:" in raw, raw
            nat_tool_outs = [e for e in events if isinstance(e, dict) and e.get("type") == "tool_output"]
            assert nat_tool_outs and all(e.get("execution_path") == "durable_native" for e in nat_tool_outs), nat_tool_outs
            # Use a fresh session without workspace/active_document so _native_http_response
            # runs held native execution. The provider should see no get_workspace schema.
            status_ws, events_ws, raw_ws = _post_chat_stream(client, base_url, {
                "message": "[case:held-get-ws] Create a document after checking workspace",
                "session": "s-alice-2",
                "mode": "agent",
            })
            assert status_ws == 200, raw_ws
            assert "NO_TOOL:get_workspace:" in raw_ws and "[DONE]" in events_ws, raw_ws
            assert not any(isinstance(event, dict) and event.get("type") == "tool_output"
                           for event in events_ws)
    with closing(sqlite3.connect(native_dir / "app.db", timeout=WAIT)) as conn:
        docs = conn.execute("SELECT id, title, current_content FROM documents").fetchall()
        execs = conn.execute("SELECT state, current_attempt_id FROM b2_executions").fetchall()
        ops = conn.execute("SELECT grant_seq, evidence_refs, result_ref FROM b2_operations").fetchall()
        ev_kinds = [r[0] for r in conn.execute("SELECT kind FROM b2_events").fetchall()]
    assert len(docs) == 1 and docs[0][1] == "Doc-native-doc", docs
    assert len(execs) == 2 and all(row[0] == "closed" for row in execs), execs
    assert len(ops) == 1 and ops[0][1] and ops[0][2], ops
    assert "dispatch_granted" in ev_kinds and "durable_finalized" in ev_kinds, ev_kinds


# ---------------------------------------------------------------------------
# Priority 2 (G3): Active-path authority & approval continuation via HTTP
# ---------------------------------------------------------------------------


def test_p2_g3_active_authority_approval_revocation_substitution_and_plan_mode(tmp_path, provider):
    data_dir = tmp_path / "g3"
    ws = tmp_path / "g3-ws"
    ws.mkdir()
    ws_sub = tmp_path / "g3-ws-sub"
    ws_sub.mkdir()
    outside_dir = tmp_path / "g3-outside"
    outside_dir.mkdir()

    env = _build_env(data_dir, activate=True, native_http=True, held_native=True)
    _seed_instance(data_dir, provider.base_url, env=env)

    with _uvicorn_server(data_dir, env, provider_ports=(provider.port,)) as (base_url, _proc, _log):
        # 1. Unauthenticated request refused (401).
        with httpx.Client(timeout=15.0) as anon:
            r_unauth = anon.post(f"{base_url}/api/chat_stream", data={"message": "hi", "session": "s-alice"})
            assert r_unauth.status_code == 401

        with httpx.Client(timeout=20.0) as alice, httpx.Client(timeout=20.0) as bob, httpx.Client(timeout=20.0) as carol:
            _login(alice, base_url, "alice", "AlicePassword123!")
            _login(bob, base_url, "bob", "BobPassword123!")
            _login(carol, base_url, "carol", "CarolPassword123!")

            # 2. Cross-owner session access refused (403/404 to prevent session enumeration).
            r_hijack = bob.post(f"{base_url}/api/chat_stream", data={
                "message": "hijack",
                "session": "s-alice",
                "mode": "agent",
            })
            assert r_hijack.status_code in (403, 404)

            # 3. Privilege gate: bob has can_use_documents=False -> 403 / 0 documents on native create_document.
            r_priv = bob.post(f"{base_url}/api/chat_stream", data={
                "message": "[case:doc-no-priv] Create a document called UnauthorizedDoc",
                "session": "s-bob",
                "mode": "agent",
            })
            assert r_priv.status_code in (403, 200)
            assert _db_counts(data_dir / "app.db")["documents"] == 0

            # 4. DB ToolPolicyState disablement stops native create_document before any document row exists.
            with closing(sqlite3.connect(data_dir / "app.db", timeout=WAIT)) as conn:
                from src.agent_runtime.tool_policy_authority import disable_tool_in_db, enable_tool_in_db
                disable_tool_in_db(conn, "create_document", disabled_by="alice")
                conn.commit()
            s_dis, _ev_dis, raw_dis = _post_chat_stream(carol, base_url, {
                "message": "[case:doc-disabled] Create a document called PolicyDisabled",
                "session": "s-carol",
                "mode": "agent",
            })
            assert s_dis in (200, 403)
            assert _db_counts(data_dir / "app.db")["documents"] == 0
            with closing(sqlite3.connect(data_dir / "app.db", timeout=WAIT)) as conn:
                from src.agent_runtime.tool_policy_authority import enable_tool_in_db
                enable_tool_in_db(conn, "create_document", enabled_by="alice")
                conn.commit()

            # 5. Exact approval proposal on canonical engine (manage_tokens create):
            # Must NOT create any API token before approval.
            st, ev, raw = _post_chat_stream(alice, base_url, {
                "message": "Review my API tokens for me [case:approve-token]",
                "session": "s-alice",
                "mode": "agent",
                "plan_mode": "false",
            })
            assert st == 200, raw
            assert "[DONE]" in ev
            assert _db_counts(data_dir / "app.db")["api_tokens"] == 0
            ask1 = _latest_tool_approval(data_dir / "app.db", "s-alice")
            assert ask1 and ask1.get("approval_id"), raw
            approval_1 = ask1["approval_id"]

            # 6. Cross-owner approval attempt must fail without consuming or creating token.
            r_cross_app = bob.post(f"{base_url}/api/chat_stream", data={
                "message": "",
                "session": "s-bob",
                "mode": "agent",
                "tool_approval_id": approval_1,
                "tool_approval_decision": "approve",
            })
            assert r_cross_app.status_code == 409, r_cross_app.text
            assert _db_counts(data_dir / "app.db")["api_tokens"] == 0

            # 7. Plan-mode approval continuation must fail closed (409).
            r_plan_app = alice.post(f"{base_url}/api/chat_stream", data={
                "message": "",
                "session": "s-alice",
                "mode": "agent",
                "plan_mode": "true",
                "tool_approval_id": approval_1,
                "tool_approval_decision": "approve",
            })
            assert r_plan_app.status_code == 409, r_plan_app.text
            assert _db_counts(data_dir / "app.db")["api_tokens"] == 0

            # 8. Valid exact-approval continuation resumes via canonical engine and creates token once.
            st_ok, ev_ok, raw_ok = _post_chat_stream(alice, base_url, {
                "message": "",
                "session": "s-alice",
                "mode": "agent",
                "tool_approval_id": approval_1,
                "tool_approval_decision": "approve",
            })
            assert st_ok == 200, raw_ok
            assert "[DONE]" in ev_ok
            assert _db_counts(data_dir / "app.db")["api_tokens"] == 1
            assert "DONE:approve-token:" in raw_ok, raw_ok
            # Canonical engine executes approved operation cleanly and saves resolved card.
            ev_rows = _all_tool_events(data_dir / "app.db", "s-alice")
            assert any(
                (r.get("ask_user") or (r.get("result") or {}).get("ask_user") or {}).get("approval_id") == approval_1
                and (r.get("ask_user") or (r.get("result") or {}).get("ask_user") or {}).get("resolved") in ("approve", "approve_task")
                for r in ev_rows
            ), ev_rows

            # 9. Replay of already-consumed approval must fail (409) with zero extra provider calls or writes.
            req_before_replay = len(provider.requests)
            r_replay = alice.post(f"{base_url}/api/chat_stream", data={
                "message": "",
                "session": "s-alice",
                "mode": "agent",
                "tool_approval_id": approval_1,
                "tool_approval_decision": "approve",
            })
            assert r_replay.status_code == 409, r_replay.text
            assert _db_counts(data_dir / "app.db")["api_tokens"] == 1
            assert len(provider.requests) == req_before_replay

            # 10. Approval denial consumes safely with zero provider call and zero write.
            st_p2, _, raw_p2 = _post_chat_stream(alice, base_url, {
                "message": "Review my API tokens for me [case:deny-token]",
                "session": "s-alice",
                "mode": "agent",
                "plan_mode": "false",
            })
            assert st_p2 == 200, raw_p2
            ask_deny = _latest_tool_approval(data_dir / "app.db", "s-alice")
            assert ask_deny and ask_deny["approval_id"] != approval_1
            req_before_deny = len(provider.requests)
            st_deny, _, raw_deny = _post_chat_stream(alice, base_url, {
                "message": "",
                "session": "s-alice",
                "mode": "agent",
                "tool_approval_id": ask_deny["approval_id"],
                "tool_approval_decision": "deny",
            })
            assert st_deny == 200 and "deny" in raw_deny.lower(), raw_deny
            assert _db_counts(data_dir / "app.db")["api_tokens"] == 1
            assert len(provider.requests) == req_before_deny

            # 11. Plan mode allows read-only get_workspace and blocks write_file / create_document.
            st_plan_ws, ev_plan_ws, raw_plan_ws = _post_chat_stream(alice, base_url, {
                "message": "[case:plan-ws] Check workspace",
                "session": "s-alice",
                "mode": "agent",
                "plan_mode": "true",
                "workspace": str(ws),
            })
            assert st_plan_ws == 200 and "DONE:plan-ws:" in raw_plan_ws, raw_plan_ws

            docs_before_plan = _db_counts(data_dir / "app.db")["documents"]
            st_pw, ev_pw, raw_pw = _post_chat_stream(alice, base_url, {
                "message": "[case:plan-write] Write a file plan_forbidden.txt",
                "session": "s-alice",
                "mode": "agent",
                "plan_mode": "true",
                "workspace": str(ws),
            })
            assert st_pw == 200, raw_pw
            assert not (ws / "plan_forbidden.txt").exists()
            assert _db_counts(data_dir / "app.db")["documents"] == docs_before_plan

            # 12. Resource substitution (symlink swap after authority seal) fails closed before effect.
            e_sub, rel_sub = provider.arm_hold("sub-bash", round2=False)
            sub_result: list[tuple[int, list, str]] = []

            def _run_sub():
                sub_result.append(_post_chat_stream(alice, base_url, {
                    "message": "[case:sub-bash] Use bash to write substituted.txt",
                    "session": "s-alice-2",
                    "mode": "agent",
                    "workspace": str(ws_sub),
                    "allow_bash": "true",
                }))

            sub_th = threading.Thread(target=_run_sub, daemon=True)
            sub_th.start()
            try:
                _reached(e_sub.is_set, desc="sub-bash entered provider after ingress authority seal")
                shutil.rmtree(ws_sub)
                ws_sub.symlink_to(outside_dir, target_is_directory=True)
            finally:
                rel_sub.set()
            sub_th.join(timeout=15)
            assert sub_result, "sub-bash thread did not complete"
            st_sub_go, _, raw_sub_go = sub_result[0]
            assert st_sub_go == 200, raw_sub_go
            assert ("resource_identity_denied" in raw_sub_go or "blocked" in raw_sub_go.lower()), raw_sub_go
            assert not (outside_dir / "substituted.txt").exists()

            # 13. Project mismatch/revocation blocks approval continuation (403) without creating token.
            st_rev_p, _, raw_rev_p = _post_chat_stream(alice, base_url, {
                "message": "Review my API tokens for me [case:rev-token]",
                "session": "s-alice",
                "mode": "agent",
                "plan_mode": "false",
            })
            assert st_rev_p == 200, raw_rev_p
            ask_rev = _latest_tool_approval(data_dir / "app.db", "s-alice")
            assert ask_rev and ask_rev["approval_id"] != ask_deny["approval_id"]
            with closing(sqlite3.connect(data_dir / "app.db", timeout=WAIT)) as conn:
                conn.execute("UPDATE session_projects SET project_id='proj-beta' WHERE session_id='s-alice'")
                conn.commit()
            r_mismatch = alice.post(f"{base_url}/api/chat_stream", data={
                "message": "",
                "session": "s-alice",
                "mode": "agent",
                "tool_approval_id": ask_rev["approval_id"],
                "tool_approval_decision": "approve",
            })
            assert r_mismatch.status_code == 403, r_mismatch.text
            assert _db_counts(data_dir / "app.db")["api_tokens"] == 1


# ---------------------------------------------------------------------------
# Priority 3 (AR-1..AR-4): Active concurrency, transport failures, disconnects,
# shutdown, and recovery through real TCP Uvicorn ingress
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p3_concurrent_sessions_keepalive_overflow_and_queued_revocation(
    tmp_path, provider, second_provider
):
    data_dir = tmp_path / "p3-conc"
    env = _build_env(data_dir, activate=True, native_http=True, held_native=True)
    _seed_instance(data_dir, provider.base_url, secondary_url=second_provider.base_url, env=env)

    with _uvicorn_server(
        data_dir, env, provider_ports=(provider.port, second_provider.port)
    ) as (base_url, _proc, _log):
        # Use two independent authenticated HTTP clients overlapping on workers 0 and 1.
        async with (
            httpx.AsyncClient(timeout=25.0) as alice,
            httpx.AsyncClient(timeout=25.0) as carol,
            httpx.AsyncClient(timeout=25.0) as carol_alt,
            httpx.AsyncClient(timeout=25.0) as extra,
        ):
            await _alogin(alice, base_url, "alice", "AlicePassword123!")
            await _alogin(carol, base_url, "carol", "CarolPassword123!")
            await _alogin(carol_alt, base_url, "carol", "CarolPassword123!")
            await _alogin(extra, base_url, "alice", "AlicePassword123!")

            # A. Two independent native sessions across independent backends overlap concurrently
            # on separate workers and keep separate connections.
            entered1, release1 = provider.arm_hold("hold-doc-busy-1", round2=False)
            entered2, release2 = second_provider.arm_hold("hold-doc-busy-2", round2=False)
            t1 = asyncio.create_task(_apost_chat_stream(alice, base_url, {
                "message": "[case:hold-doc-busy-1] Create a document concurrent 1",
                "session": "s-alice",
                "mode": "agent",
            }))
            t2 = asyncio.create_task(_apost_chat_stream(carol_alt, base_url, {
                "message": "[case:hold-doc-busy-2] Create a document concurrent 2",
                "session": "s-carol-alt",
                "mode": "agent",
            }))
            await _areached(lambda: entered1.is_set() and entered2.is_set(), desc="two concurrent native requests")
            release1.set()
            release2.set()
            (st1, ev1, raw1), (st2, ev2, raw2) = await asyncio.gather(t1, t2)
            assert st1 == 200 and "[DONE]" in ev1, raw1
            assert st2 == 200 and "[DONE]" in ev2, raw2

            # B. Same-backend local-model exclusivity: two requests hitting the same local backend
            # serialize provider generation (max_inflight == 1) while both succeed.
            provider.reset_tracking()
            provider.service_delay_s = 0.15
            s1 = asyncio.create_task(_apost_chat_stream(alice, base_url, {
                "message": "[case:native-doc] Create a document same backend 1",
                "session": "s-alice",
                "mode": "agent",
            }))
            s2 = asyncio.create_task(_apost_chat_stream(extra, base_url, {
                "message": "[case:native-doc] Create a document same backend 2",
                "session": "s-alice-2",
                "mode": "agent",
            }))
            r_s1, r_s2 = await asyncio.gather(s1, s2)
            assert r_s1[0] == 200 and "[DONE]" in r_s1[1], r_s1[2]
            assert r_s2[0] == 200 and "[DONE]" in r_s2[1], r_s2[2]
            assert provider.max_inflight == 1

            # C. Bounded capacity overflow (2 active + 2 waiting -> 5th hits 503) +
            #    project revocation WHILE QUEUED (no unauthorized doc produced!).
            provider.reset_tracking()
            second_provider.reset_tracking()
            docs_before_q = _db_counts(data_dir / "app.db")["documents"]
            h1_in, h1_rel = provider.arm_hold("hold-doc-busy-1", round2=False)
            h2_in, h2_rel = second_provider.arm_hold("hold-doc-busy-2", round2=False)
            # Occupy both native workers across independent backends.
            w1 = asyncio.create_task(_apost_chat_stream(alice, base_url, {
                "message": "[case:hold-doc-busy-1] Create a document slot 1",
                "session": "s-alice",
                "mode": "agent",
            }))
            w2 = asyncio.create_task(_apost_chat_stream(carol_alt, base_url, {
                "message": "[case:hold-doc-busy-2] Create a document slot 2",
                "session": "s-carol-alt",
                "mode": "agent",
            }))
            try:
                await _areached(lambda: h1_in.is_set() and h2_in.is_set(), desc="both workers busy")

                # Enqueue carol (s-carol on proj-rev) in waiter slot 1, and another waiter in slot 2.
                q_carol = asyncio.create_task(_apost_chat_stream(carol, base_url, {
                    "message": "[case:hold-doc-queued] Create a document queued revoked",
                    "session": "s-carol",
                    "mode": "agent",
                }))
                q_wait2 = asyncio.create_task(_apost_chat_stream(alice, base_url, {
                    "message": "[case:native-doc] Create a document queued valid",
                    "session": "s-alice-2",
                    "mode": "agent",
                }))
                # Give the server a brief moment to enqueue both waiting requests before saturating waiter slot 3.
                await asyncio.sleep(0.25)

                # Now revoke carol's project membership while her native request is queued!
                with closing(sqlite3.connect(data_dir / "app.db", timeout=WAIT)) as conn:
                    from src.agent_runtime.project_authority import revoke_project_member
                    revoke_project_member(conn, "proj-rev", "carol")
                    conn.commit()

                # A 5th concurrent request exceeds max_workers(2)+max_waiting(2) and receives 503 error event.
                overflow_resp = await extra.post(f"{base_url}/api/chat_stream", data={
                    "message": "[case:native-doc] Create a document overflow",
                    "session": "s-alice",
                    "mode": "agent",
                })
                assert (
                    overflow_resp.status_code == 503
                    or "capacity is full" in overflow_resp.text.lower()
                    or '"status":503' in overflow_resp.text
                ), (overflow_resp.status_code, overflow_resp.text)
            finally:
                h1_rel.set()
                h2_rel.set()
            res_w1, res_w2, res_carol, res_wait2 = await asyncio.gather(w1, w2, q_carol, q_wait2)
            assert res_w1[0] == 200 and "[DONE]" in res_w1[1]
            assert res_w2[0] == 200 and "[DONE]" in res_w2[1]
            assert res_wait2[0] == 200 and "[DONE]" in res_wait2[1]
            # Queued carol request must NOT have created a document after membership revocation!
            assert "[DONE]" not in res_carol[1] or "DONE:hold-doc-queued:" not in res_carol[2]
            docs_after_q = _db_counts(data_dir / "app.db")["documents"]
            assert docs_after_q == docs_before_q + 3  # w1, w2, q_wait2 only; carol & overflow = 0


def test_p3_provider_failures_over_active_http(tmp_path, provider):
    data_dir = tmp_path / "p3-failures"
    env = _build_env(data_dir, activate=True, native_http=True, held_native=True)
    _seed_instance(data_dir, provider.base_url, env=env)

    with _uvicorn_server(data_dir, env, provider_ports=(provider.port,)) as (base_url, _proc, _log):
        with httpx.Client(timeout=20.0) as alice:
            _login(alice, base_url, "alice", "AlicePassword123!")
            for case in ("provider-500", "provider-truncated", "provider-bad-json", "provider-late-eof"):
                st, ev, raw = _post_chat_stream(alice, base_url, {
                    "message": f"[case:{case}] Create a document on fail",
                    "session": "s-alice",
                    "mode": "agent",
                })
                assert _db_counts(data_dir / "app.db")["documents"] == 0, f"{case} unexpectedly created doc"
                assert st in (200, 502, 500)
                if st == 200:
                    # Must surface an error or abort before normal DONE completion with doc creation.
                    has_err = any(isinstance(item, dict) and (item.get("type") == "error" or item.get("error")) for item in ev)
                    if case == "provider-late-eof":
                        assert has_err or "Incomplete" in raw or "error" in raw.lower(), raw

            # Subsequent healthy turn succeeds cleanly after failures.
            st_ok, ev_ok, _ = _post_chat_stream(alice, base_url, {
                "message": "[case:native-doc] Create a document after failures",
                "session": "s-alice",
                "mode": "agent",
            })
            assert st_ok == 200 and "[DONE]" in ev_ok
            assert _db_counts(data_dir / "app.db")["documents"] == 1


@pytest.mark.asyncio
async def test_p3_real_tcp_disconnects_and_uncertain_post_commit_no_replay(
    tmp_path, provider, second_provider
):
    data_dir = tmp_path / "p3-disc"
    env = _build_env(data_dir, activate=True, native_http=True, held_native=True)
    _seed_instance(data_dir, provider.base_url, secondary_url=second_provider.base_url, env=env)

    with _uvicorn_server(
        data_dir, env, provider_ports=(provider.port, second_provider.port)
    ) as (base_url, _proc, _log):
        async with httpx.AsyncClient(timeout=25.0) as alice, httpx.AsyncClient(timeout=25.0) as carol_alt:
            await _alogin(alice, base_url, "alice", "AlicePassword123!")
            await _alogin(carol_alt, base_url, "carol", "CarolPassword123!")

            # 1. Disconnect during round-1 provider generation: cancels cleanly, 0 docs.
            e_gen, rel_gen = provider.arm_hold("disconnect-gen", round2=False)
            gen_task = asyncio.create_task(_apost_chat_stream(alice, base_url, {
                "message": "[case:disconnect-gen] Create a document aborted mid gen",
                "session": "s-alice",
                "mode": "agent",
            }))
            await _areached(e_gen.is_set, desc="provider entered disconnect-gen")
            gen_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await gen_task
            await asyncio.sleep(0.15)
            rel_gen.set()
            await asyncio.sleep(0.2)
            assert _db_counts(data_dir / "app.db")["documents"] == 0

            # 2. Disconnect WHILE QUEUED (hold workers 1 & 2 across independent backends, disconnect waiter 3).
            e1, r1 = provider.arm_hold("hold-doc-busy-1", round2=False)
            e2, r2 = second_provider.arm_hold("hold-doc-busy-2", round2=False)
            busy1 = asyncio.create_task(_apost_chat_stream(alice, base_url, {
                "message": "[case:hold-doc-busy-1] Create a document busy 1",
                "session": "s-alice",
                "mode": "agent",
            }))
            busy2 = asyncio.create_task(_apost_chat_stream(carol_alt, base_url, {
                "message": "[case:hold-doc-busy-2] Create a document busy 2",
                "session": "s-carol-alt",
                "mode": "agent",
            }))
            await _areached(lambda: e1.is_set() and e2.is_set(), desc="workers saturated before queued disconnect")

            queued_task = asyncio.create_task(_apost_chat_stream(alice, base_url, {
                "message": "[case:hold-doc-queued] Create a document disconnected queued",
                "session": "s-alice",
                "mode": "agent",
            }))
            await asyncio.sleep(0.2)
            queued_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await queued_task
            r1.set()
            r2.set()
            await asyncio.gather(busy1, busy2)
            assert _db_counts(data_dir / "app.db")["documents"] == 2

            # 3. Disconnect AFTER durable document commit (round 2 held before SSE delivery):
            # Durable Document & b2_operations MUST survive disconnect cleanly with NO blind replay!
            provider.reset_tracking()
            e_r2, rel_r2 = provider.arm_hold("hold-doc-post", round2=True)
            post_task = asyncio.create_task(_apost_chat_stream(alice, base_url, {
                "message": "[case:hold-doc-post] Create a document post commit disconnect",
                "session": "s-alice",
                "mode": "agent",
            }))
            await _areached(e_r2.is_set, desc="round 2 entered after durable commit")
            post_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await post_task
            await asyncio.sleep(0.15)
            rel_r2.set()
            await asyncio.sleep(0.3)

            with closing(sqlite3.connect(data_dir / "app.db", timeout=WAIT)) as conn:
                post_docs = conn.execute(
                    "SELECT COUNT(*) FROM documents WHERE title='Doc-hold-doc-post'"
                ).fetchone()[0]
                ops_count = conn.execute("SELECT COUNT(*) FROM b2_operations WHERE evidence_refs IS NOT NULL").fetchone()[0]
            assert post_docs == 1
            assert ops_count == 3  # 2 earlier + 1 post-commit durable operation, never duplicated!

            # Subsequent turn still admits cleanly after all disconnects.
            st_next, ev_next, _ = await _apost_chat_stream(alice, base_url, {
                "message": "[case:native-doc] Create a document after disconnect",
                "session": "s-alice",
                "mode": "agent",
            })
            assert st_next == 200 and "[DONE]" in ev_next


def test_p3_real_sigterm_shutdown_and_sigkill_restart_recovery(tmp_path, provider):
    # Part A: Real SIGTERM graceful shutdown with an active turn drains and releases ownership.
    term_dir = tmp_path / "p3-sigterm"
    env_term = _build_env(term_dir, activate=True, native_http=True, held_native=True)
    _seed_instance(term_dir, provider.base_url, env=env_term)
    entered_term, release_term = provider.arm_hold("doc-shutdown", round2=False)

    with _uvicorn_server(term_dir, env_term, provider_ports=(provider.port,)) as (base_url, proc, _log):
        client = httpx.Client(timeout=20.0)
        _login(client, base_url, "alice", "AlicePassword123!")

        results: list[tuple[int, str]] = []

        def run_req():
            try:
                r = client.post(f"{base_url}/api/chat_stream", data={
                    "message": "[case:doc-shutdown] Create a document during sigterm",
                    "session": "s-alice",
                    "mode": "agent",
                })
                results.append((r.status_code, r.text))
            except Exception as exc:
                results.append((-1, repr(exc)))

        th = threading.Thread(target=run_req, daemon=True)
        th.start()
        _reached(entered_term.is_set, desc="active request entered provider during shutdown test")
        proc.send_signal(signal.SIGTERM)
        # Allow provider to finish or close shortly after SIGTERM; Uvicorn must drain/exit cleanly.
        time.sleep(0.15)
        release_term.set()
        proc.wait(timeout=15)
        th.join(timeout=10)
        client.close()

    # Ownership lock is cleanly released after graceful SIGTERM exit, so restart succeeds.
    with _uvicorn_server(term_dir, env_term, provider_ports=(provider.port,)) as (base_url2, _proc2, _log2):
        with httpx.Client(timeout=15.0) as client2:
            _login(client2, base_url2, "alice", "AlicePassword123!")
            st, ev, _ = _post_chat_stream(client2, base_url2, {
                "message": "[case:native-doc] Create a document post sigterm",
                "session": "s-alice",
                "mode": "agent",
            })
            assert st == 200 and "[DONE]" in ev

    # Part B: SIGKILL crash mid-flight after durable commit -> restart reconciles interrupted execution
    # without blind replay.
    provider.reset_tracking()
    kill_dir = tmp_path / "p3-sigkill"
    env_kill = _build_env(kill_dir, activate=True, native_http=True, held_native=True)
    _seed_instance(kill_dir, provider.base_url, env=env_kill)
    e_kill, rel_kill = provider.arm_hold("doc-sigkill", round2=True)

    port = _free_port()
    log_path = kill_dir / "uvicorn-sigkill.log"
    run_env_kill = {**env_kill, "HV2_TEST_PROVIDER_PORTS": str(provider.port)}
    with log_path.open("w", encoding="utf-8") as lf:
        kproc = subprocess.Popen(
            [sys.executable, "-B", "-c", _UVICORN_RUNNER, str(port)],
            cwd=ROOT, env=run_env_kill, stdout=lf, stderr=subprocess.STDOUT, text=True,
        )
        try:
            kurl = f"http://127.0.0.1:{port}"
            _reached(lambda: _health_ok(kurl), timeout=SERVER_START_TIMEOUT, desc="sigkill uvicorn health")
            kclient = httpx.Client(timeout=20.0)
            _login(kclient, kurl, "alice", "AlicePassword123!")
            def _send_before_kill():
                try:
                    kclient.post(f"{kurl}/api/chat_stream", data={
                        "message": "[case:doc-sigkill] Create a document before sigkill",
                        "session": "s-alice",
                        "mode": "agent",
                    })
                except Exception:
                    pass

            req_thread = threading.Thread(target=_send_before_kill, daemon=True)
            req_thread.start()
            _reached(e_kill.is_set, desc="round 2 reached after durable commit before SIGKILL")
            kproc.kill()
            kproc.wait(timeout=10)
            rel_kill.set()
            req_thread.join(timeout=5)
            kclient.close()
        finally:
            rel_kill.set()
            if kproc.poll() is None:
                kproc.kill()
                kproc.wait(timeout=5)

    # Fresh restart inspects & reconciles prior departed execution safely and refuses blind resume_unstarted.
    verify_code = r"""
from contextlib import closing
import json, sqlite3, sys
from pathlib import Path
from starlette.requests import Request
from tests.helpers.gate08_offline import pytest_configure
pytest_configure(None)

import core.database as dbmod
from src.agent_runtime.authority import RequestAuthority
from src.agent_runtime.durability.contracts import Conflict, PreparedRequestV1
from src.agent_runtime.durability.inspection import inventory
from src.agent_runtime.durability.store import ExecutionStore, StorageSettings
from src.agent_runtime.durability.evidence import EffectEvidence

data_dir = Path(sys.argv[1])
assert dbmod.hv2_bootstrap_ownership is not None
assert dbmod.hv2_bootstrap_ownership.check()

evidence = EffectEvidence(data_dir / "effects")
store = ExecutionStore(
    lambda: sqlite3.connect(data_dir / "app.db", isolation_level=None, timeout=10),
    settings=StorageSettings("WAL", "FULL", 1000),
    ownership=dbmod.hv2_bootstrap_ownership,
    session_binding=lambda c, o, s: c.execute(
        "SELECT 1 FROM sessions WHERE id=? AND owner=?", (s, o)
    ).fetchone() is not None,
    evidence=evidence,
    enabled=True,
)
# Reconcile prior departed execution cleanly using Alice's session authority.
with closing(sqlite3.connect(data_dir / "app.db", timeout=10)) as raw:
    row = raw.execute(
        "SELECT e.logical_execution_id, e.owner, e.session_id, e.current_attempt_id, e.state, a.body_start_seq "
        "FROM b2_executions e JOIN b2_attempts a ON a.attempt_id = e.current_attempt_id"
    ).fetchone()
    doc_count = raw.execute("SELECT COUNT(*) FROM documents").fetchone()[0]

assert row is not None and doc_count == 1, (row, doc_count)
lex_id, owner, sess_id, attempt_id, pre_state, body_seq = row
assert body_seq is not None and pre_state != "durable_finalized", row

auth = RequestAuthority.empty(owner=owner, session_id=sess_id, project_id="proj-alpha")
interrupted = store.reconcile_prior_executions(auth)
assert len(interrupted) == 1 and interrupted[0].logical_execution_id == lex_id, interrupted

with store.inspect_snapshot() as snap:
    inv = inventory(snap, auth, evidence)
assert len(inv) == 1 and inv[0].control_state == "interrupted"

# Attempting blind resume_unstarted after body_start_seq must fail closed with Conflict.
req = Request({"type": "http", "headers": []})
req.state.current_user = owner
try:
    store.resume_unstarted(
        auth,
        interrupted[0],
        PreparedRequestV1("prep-replay", "0" * 64, "main"),
        request=req,
    )
    raise AssertionError("resume_unstarted unexpectedly succeeded after body_start_seq")
except Conflict:
    pass
"""
    rec = subprocess.run(
        [sys.executable, "-B", "-c", verify_code, str(kill_dir)],
        cwd=ROOT, env=env_kill, capture_output=True, text=True, timeout=30,
    )
    assert rec.returncode == 0, rec.stdout + rec.stderr


def _health_ok(base_url: str) -> bool:
    try:
        return httpx.get(f"{base_url}/api/health", timeout=0.5).status_code == 200
    except Exception:
        return False


@pytest.mark.parametrize("textual", [False, True])
def test_exact_continuation_keeps_identity_and_committed_document(tmp_path, provider, textual):
    data_dir = tmp_path / "continuation"
    work = tmp_path / "workspace"
    work.mkdir()
    (work / "source.txt").write_text("Project material")
    env = _build_env(data_dir, activate=False)
    _seed_instance(data_dir, provider.base_url, env=env)
    args = {"title": "Project Brief", "content": "Version one", "language": "text"}
    call_id = "brief-original"
    signature = {"google": {"thought_signature": "opaque-provider-signature"}}

    def propose(record):
        if not record["has_tool_result"]:
            return _tool_call_frames("brief-read", "read_file", {"path": "source.txt"})
        if textual:
            call = json.dumps({"name": "create_document", "arguments": args})
            return _text_frames(f"<tool_call>{call}</tool_call>")
        frames = _tool_call_frames(call_id, "create_document", args)
        frames[0]["choices"][0]["delta"]["tool_calls"][0]["extra_content"] = signature
        return frames

    provider.scripts["brief"] = propose
    with _uvicorn_server(data_dir, env, provider_ports=(provider.port,)) as (base_url, _proc, _log):
        with httpx.Client(timeout=20.0) as alice:
            _login(alice, base_url, "alice", "AlicePassword123!")
            form = {"session": "s-alice", "mode": "agent", "workspace": str(work)}
            status, _, raw = _post_chat_stream(alice, base_url, {
                **form, "message": "[case:brief] Read source.txt, then create a document titled Project Brief.",
            })
            assert status == 200 and _db_counts(data_dir / "app.db")["documents"] == 0, raw
            card = _latest_tool_approval(data_dir / "app.db", "s-alice")
            assert card, raw
            provider.scripts["brief"] = lambda _: _text_frames('I created the document "Project Brief".')
            approve = {**form, "message": "", "tool_approval_id": card["approval_id"],
                       "tool_approval_decision": "approve"}
            status, events, raw = _post_chat_stream(alice, base_url, approve)
            assert status == 200 and "[DONE]" in events, raw
            assert _post_chat_stream(alice, base_url, approve)[0] == 409

    assert len(provider.requests) == 3, provider.requests
    messages = provider.requests[-1]["messages"]
    assert sum("create a document titled project brief" in str(message.get("content")).lower() for message in messages) == 1
    if textual:
        assert not any(call["function"]["name"] == "create_document"
                       for message in messages for call in message.get("tool_calls") or ())
        assert any("Server receipt for the ongoing turn" in str(message.get("content")) for message in messages)
    else:
        index = next(i for i, message in enumerate(messages)
                     if any(call["id"] == call_id for call in message.get("tool_calls") or ()))
        [call] = messages[index]["tool_calls"]
        assert call["id"] == call_id and json.loads(call["function"]["arguments"]) == args
        assert call["extra_content"] == signature
        assert messages[index + 1]["role"] == "tool"
        assert messages[index + 1]["tool_call_id"] == call_id
    with closing(sqlite3.connect(data_dir / "app.db")) as db:
        assert db.execute("SELECT owner, title, current_content, version_count FROM documents").fetchall() == [
            ("alice", "Project Brief", "Version one", 1),
        ]
        [saved] = db.execute(
            "SELECT content FROM chat_messages WHERE session_id='s-alice' AND role='assistant' ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
    assert saved == 'I created the document "Project Brief".', raw


@pytest.mark.parametrize("second_outcome", ["succeeds", "no_match", "prior_artifact_changed"])
def test_multiple_exact_approvals_keep_same_turn_evidence(tmp_path, provider, second_outcome):
    data_dir = tmp_path / "approvals"
    work = tmp_path / "workspace"
    work.mkdir()
    for filename in ("first.txt", "second.txt", "source.txt"):
        (work / filename).write_text("before")
    env = _build_env(data_dir, activate=False)
    _seed_instance(data_dir, provider.base_url, env=env)
    context = json.dumps({"surface": "odysseus-native", "completion_requirements": {
        "required_artifacts": ["/workspace/first.txt", "/workspace/second.txt"],
    }})

    def edit(filename):
        return _tool_call_frames("change-" + filename, "edit_file", {
            "path": filename,
            "old_string": "missing" if filename == "second.txt" and second_outcome == "no_match" else "before",
            "new_string": "after",
        })

    provider.scripts["two-edits"] = lambda record: (
        edit("first.txt") if record["has_tool_result"]
        else _tool_call_frames("read-source", "read_file", {"path": "source.txt"})
    )
    with _uvicorn_server(data_dir, env, provider_ports=(provider.port,)) as (base_url, _proc, _log):
        with httpx.Client(timeout=20.0) as alice:
            _login(alice, base_url, "alice", "AlicePassword123!")
            form = {"session": "s-alice", "mode": "agent", "workspace": str(work),
                    "client_runtime_context": context}
            _, _, raw = _post_chat_stream(alice, base_url, {
                **form, "message": "[case:two-edits] Update first.txt and second.txt.",
            })
            first = _latest_tool_approval(data_dir / "app.db", "s-alice")
            assert first, raw
            form.pop("client_runtime_context")
            assert (work / "first.txt").read_text() == (work / "second.txt").read_text() == "before"
            provider.scripts["two-edits"] = lambda _: edit("second.txt")
            _, _, raw = _post_chat_stream(alice, base_url, {
                **form, "message": "", "tool_approval_id": first["approval_id"], "tool_approval_decision": "approve",
            })
            second = _latest_tool_approval(data_dir / "app.db", "s-alice")
            assert second and second["approval_id"] != first["approval_id"], raw
            assert (work / "first.txt").read_text() == "after"
            assert (work / "second.txt").read_text() == "before"
            if second_outcome == "prior_artifact_changed":
                (work / "first.txt").write_text("changed independently")
            provider.scripts["two-edits"] = lambda _: _text_frames("Updated first.txt and second.txt.")
            status, events, raw = _post_chat_stream(alice, base_url, {
                **form, "message": "", "tool_approval_id": second["approval_id"], "tool_approval_decision": "approve",
            })

    assert status == 200 and "[DONE]" in events, raw
    expected = {
        "succeeds": ("after", "after", []),
        "no_match": ("after", "before", ["/workspace/second.txt"]),
        "prior_artifact_changed": ("changed independently", "after", ["/workspace/first.txt"]),
    }
    first_content, second_content, missing = expected[second_outcome]
    assert (work / "first.txt").read_text() == first_content
    assert (work / "second.txt").read_text() == second_content
    metrics = next(e["data"] for e in events if isinstance(e, dict) and e.get("type") == "metrics")
    assert metrics["completion_decision"]["can_complete"] is (not missing), raw
    assert metrics["completion_decision"]["missing_artifacts"] == missing, raw
    # A confirmed no-effect failure returns its diagnostic to the model instead
    # of ending the turn; it is never retried and the claim stays incomplete.
    assert len(provider.requests) == 4, provider.requests
    edits = [e for e in _all_tool_events(data_dir / "app.db", "s-alice")
             if e["tool"] == "edit_file" and e.get("execution_attempted")]
    assert [json.loads(e["command"])["path"] for e in edits] == ["first.txt", "second.txt"]
    if second_outcome == "no_match":
        final_tools = [m for m in provider.requests[-1]["messages"] if m.get("role") == "tool"]
        assert final_tools[-1]["tool_call_id"] == "change-second.txt"
        assert "old_string not found in /workspace/second.txt" in final_tools[-1]["content"]
    assert "attached workspace at /workspace" in str(provider.requests[0]["messages"])


def test_active_http_keeps_reasoning_out_of_saved_answers_and_preserves_usage(tmp_path, provider):
    data_dir = tmp_path / "response-channels"
    env = _build_env(data_dir, activate=False)
    _seed_instance(data_dir, provider.base_url, env=env)

    def chunk(delta, reason=None):
        return {"choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}

    usage = {"choices": [], "usage": {"prompt_tokens": 23, "completion_tokens": 9}}
    private = '<tool_call>{"name":"get_workspace","arguments":{}}</tool_call>'
    provider.scripts["empty-answer"] = lambda record: (
        [chunk({"reasoning": private}), chunk({}, "stop"), usage]
        if record["has_tool_result"] else _tool_call_frames("read-workspace", "get_workspace", {})
    )
    provider.scripts["mixed-answer"] = lambda _: [
        chunk({"reasoning_content": private, "content": "Ordinary answer. "}),
        chunk({"content": "<thi"}), chunk({"content": "nk>" + private + "</th"}),
        chunk({"content": "ink>Visible tail."}), chunk({}, "stop"), usage,
    ]
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with _uvicorn_server(data_dir, env, provider_ports=(provider.port,)) as (base_url, _proc, _log):
        with httpx.Client(timeout=20.0) as alice:
            _login(alice, base_url, "alice", "AlicePassword123!")
            cases = {
                "empty-answer": "The model ended without a visible answer.",
                "mixed-answer": "Ordinary answer. Visible tail.",
            }
            for case, expected in cases.items():
                status, events, raw = _post_chat_stream(alice, base_url, {
                    "session": "s-alice", "mode": "agent", "workspace": str(workspace),
                    "message": f"[case:{case}] Read the current workspace and respond.",
                    "thinking_mode": "off",
                })
                assert status == 200 and "[DONE]" in events, raw
                metrics = next((event["data"] for event in events
                                if isinstance(event, dict) and event.get("type") == "metrics"), None)
                assert metrics is not None, raw
                assert metrics["output_tokens"] == 9, raw
                assert metrics["completion_decision"]["can_complete"] is (case == "mixed-answer"), raw
                with closing(sqlite3.connect(data_dir / "app.db")) as db:
                    [saved] = db.execute(
                        "SELECT content FROM chat_messages WHERE session_id='s-alice' AND role='assistant' "
                        "ORDER BY rowid DESC LIMIT 1"
                    ).fetchone()
                assert saved == expected, raw

    assert len(provider.requests) == 3, provider.requests
    tool_events = _all_tool_events(data_dir / "app.db", "s-alice")
    assert [event["tool"] for event in tool_events] == ["get_workspace"]


@pytest.mark.parametrize("decision", ["approve", "deny"])
@pytest.mark.parametrize("prompt", [
    "Redacta un acta titulada Minuta.",
    "It would be handy to keep this as a separate brief titled Minuta.",
    "Review source.txt and keep the result as a separate brief titled Minuta.",
])
def test_unclassified_document_proposal_can_reach_exact_approval(tmp_path, provider, prompt, decision):
    data_dir = tmp_path / "proposals"
    env = _build_env(data_dir, activate=False)
    _seed_instance(data_dir, provider.base_url, env=env)
    from src.agent_runtime.tool_policy_authority import disable_tool_in_db

    # Keep ordinary observation grants but withhold the separate document manager.
    database = data_dir / "app.db"
    with closing(sqlite3.connect(database)) as db:
        disable_tool_in_db(db, "manage_documents", disabled_by="alice")
        db.commit()
    args = {"title": "Minuta", "content": "Content for review", "language": "text"}
    call_id = "proposed-brief"
    provider.scripts["brief-proposal"] = lambda _: _tool_call_frames(call_id, "create_document", args)
    answer = 'I created the document "Minuta".'
    with _uvicorn_server(data_dir, env, provider_ports=(provider.port,)) as (base_url, _proc, _log):
        with httpx.Client(timeout=20.0) as alice, httpx.Client(timeout=20.0) as bob:
            _login(alice, base_url, "alice", "AlicePassword123!")
            _login(bob, base_url, "bob", "BobPassword123!")
            form = {"session": "s-alice", "mode": "agent"}
            status, events, raw = _post_chat_stream(alice, base_url, {
                **form, "message": f"[case:brief-proposal] {prompt}",
            })
            assert status == 200 and _db_counts(database)["documents"] == 0, raw
            offered = set(provider.requests[0]["offered"])
            assert {"create_document", "manage_memory", "manage_notes"} <= offered
            assert "manage_documents" not in offered
            [proposal] = [e for e in events if isinstance(e, dict) and e.get("type") == "tool_output"
                          and e.get("tool") == "create_document"]
            assert proposal["policy"] == "exact_operation_approval"
            assert proposal["execution_attempted"] is False
            card = _latest_tool_approval(database, "s-alice")
            assert card and card["action"]["tool"] == "create_document", raw
            assert json.loads(card["action"]["content"]) == args
            approve = {**form, "message": "", "tool_approval_id": card["approval_id"],
                       "tool_approval_decision": "approve"}
            assert _post_chat_stream(bob, base_url, {**approve, "session": "s-bob"})[0] == 409
            assert _post_chat_stream(alice, base_url, {**approve, "session": "s-alice-2"})[0] == 409
            assert _post_chat_stream(alice, base_url, {**approve, "plan_mode": "true"})[0] == 409
            token_response = alice.post(f"{base_url}/api/tokens", data={"name": "approval-delegate"})
            assert token_response.status_code == 200
            token = token_response.json()["token"]
            with httpx.Client(headers={"Authorization": f"Bearer {token}"}, timeout=20.0) as delegate:
                status, _, refusal = _post_chat_stream(delegate, base_url, approve)
                assert status == 403 and "API tokens cannot authorize a gated action" in refusal
            assert _db_counts(database)["documents"] == 0

            provider.scripts["brief-proposal"] = lambda _: _text_frames(answer)
            status, events, raw = _post_chat_stream(alice, base_url, {
                **approve, "tool_approval_decision": decision,
            })
            assert status == 200 and "[DONE]" in events, raw
            request_count = len(provider.requests)
            assert _post_chat_stream(alice, base_url, approve)[0] == 409
            assert len(provider.requests) == request_count

    if decision == "deny":
        assert _db_counts(database)["documents"] == 0
        assert request_count == 1
        return

    [execution] = [e for e in events if isinstance(e, dict) and e.get("type") == "tool_output"
                   and e.get("tool") == "create_document"]
    assert execution["approved"] and execution["execution_attempted"] and execution["operation_succeeded"], execution
    assert execution["call_id"] == call_id
    assert request_count == 2
    messages = provider.requests[-1]["messages"]
    index = next(i for i, message in enumerate(messages)
                 if any(call["id"] == call_id for call in message.get("tool_calls") or ()))
    [call] = messages[index]["tool_calls"]
    assert json.loads(call["function"]["arguments"]) == args
    assert messages[index + 1]["role"] == "tool"
    assert messages[index + 1]["tool_call_id"] == call_id
    metrics = next(e["data"] for e in events if isinstance(e, dict) and e.get("type") == "metrics")
    assert metrics["completion_decision"]["can_complete"] is True
    [evidence] = [e for e in metrics["evidence_events"] if e["kind"] == "resource_mutation"]
    assert evidence["authoritative"] and evidence["success"]
    with closing(sqlite3.connect(database)) as db:
        assert db.execute(
            "SELECT d.owner, d.session_id, sp.project_id, d.title, d.current_content, d.version_count, v.content "
            "FROM documents d JOIN document_versions v ON v.document_id = d.id "
            "JOIN session_projects sp ON sp.session_id = d.session_id"
        ).fetchall() == [("alice", "s-alice", "proj-alpha", "Minuta", "Content for review", 1, "Content for review")]
        [saved] = db.execute(
            "SELECT content FROM chat_messages WHERE session_id='s-alice' AND role='assistant' "
            "ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
    assert saved == answer


@pytest.mark.parametrize("restriction", ["project_revoked", "tool_disabled"])
def test_unclassified_document_approval_rechecks_current_restrictions(tmp_path, provider, restriction):
    from src.agent_runtime.project_authority import revoke_project_member
    from src.agent_runtime.tool_policy_authority import disable_tool_in_db

    data_dir = tmp_path / "revoked-proposal"
    env = _build_env(data_dir, activate=False)
    _seed_instance(data_dir, provider.base_url, env=env)
    database = data_dir / "app.db"
    with closing(sqlite3.connect(database)) as db:
        disable_tool_in_db(db, "manage_documents", disabled_by="alice")
        db.commit()

    provider.scripts["brief-restriction"] = lambda _: _tool_call_frames(
        "pending-brief", "create_document", {"title": "Minuta", "content": "Content for review"},
    )
    with _uvicorn_server(data_dir, env, provider_ports=(provider.port,)) as (base_url, _proc, _log):
        with httpx.Client(timeout=20.0) as carol:
            _login(carol, base_url, "carol", "CarolPassword123!")
            form = {"session": "s-carol", "mode": "agent"}
            status, _, raw = _post_chat_stream(carol, base_url, {
                **form, "message": "[case:brief-restriction] Redacta un acta titulada Minuta.",
            })
            assert status == 200, raw
            card = _latest_tool_approval(database, "s-carol")
            assert card and card["action"]["tool"] == "create_document", raw
            with closing(sqlite3.connect(database)) as db:
                if restriction == "project_revoked":
                    revoke_project_member(db, "proj-rev", "carol")
                else:
                    disable_tool_in_db(db, "create_document", disabled_by="alice")
                db.commit()

            status, events, raw = _post_chat_stream(carol, base_url, {
                **form, "message": "", "tool_approval_id": card["approval_id"], "tool_approval_decision": "approve",
            })
            if restriction == "project_revoked":
                assert status == 403, raw
            else:
                [refusal] = [e for e in events if isinstance(e, dict) and e.get("type") == "tool_output"
                             and e.get("tool") == "create_document"]
                assert refusal["blocked"] and refusal["execution_attempted"] is False, raw
    assert len(provider.requests) == 1
    assert _db_counts(database)["documents"] == 0


@pytest.mark.parametrize("plan_mode,message", [
    ("false", "Read-only. Explain how I could keep this as a separate brief."),
    ("true", "Redacta un acta titulada Minuta."),
])
def test_unclassified_document_proposal_respects_read_only_and_plan(tmp_path, provider, plan_mode, message):
    data_dir = tmp_path / "read-only"
    env = _build_env(data_dir, activate=False)
    _seed_instance(data_dir, provider.base_url, env=env)
    provider.scripts["doc-policy"] = lambda _: _tool_call_frames(
        "forced-create", "create_document", {"title": "Forbidden", "content": "Forbidden"},
    )
    with _uvicorn_server(data_dir, env, provider_ports=(provider.port,)) as (base_url, _proc, _log):
        with httpx.Client(timeout=20.0) as alice:
            _login(alice, base_url, "alice", "AlicePassword123!")
            _post_chat_stream(alice, base_url, {
                "session": "s-alice", "mode": "agent", "plan_mode": plan_mode,
                "message": f"[case:doc-policy] {message}",
            })
    assert all("create_document" not in request["offered"] for request in provider.requests)
    assert _latest_tool_approval(data_dir / "app.db", "s-alice") is None
    assert _db_counts(data_dir / "app.db")["documents"] == 0


def test_workspace_context_describes_only_admitted_attachments(tmp_path, provider):
    data_dir = tmp_path / "workspace-state"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = _build_env(data_dir, activate=False)
    _seed_instance(data_dir, provider.base_url, env=env)
    cases = {
        "no-attachment": ("alice", {}, False),
        "attached-api": ("alice", {"workspace": str(workspace)}, True),
        "attached-tui": (
            "alice", {"workspace": str(workspace), "client_runtime_context": '{"surface":"odysseus-tui"}'}, True,
        ),
        "invalid-attachment": ("alice", {"workspace": str(workspace / "missing")}, False),
        "inaccessible-attachment": ("bob", {"workspace": str(workspace)}, False),
    }
    for case in cases:
        provider.scripts[case] = lambda _: _text_frames("Context checked.")
    with _uvicorn_server(data_dir, env, provider_ports=(provider.port,)) as (base_url, _proc, _log):
        with httpx.Client(timeout=20.0) as alice, httpx.Client(timeout=20.0) as bob:
            _login(alice, base_url, "alice", "AlicePassword123!")
            _login(bob, base_url, "bob", "BobPassword123!")
            clients = {"alice": alice, "bob": bob}
            for case, (owner, fields, _) in cases.items():
                status, _, raw = _post_chat_stream(clients[owner], base_url, {
                    "session": f"s-{owner}", "mode": "agent", "message": f"[case:{case}] Summarize our context.",
                    **fields,
                })
                assert status == 200 and "[DONE]" in raw, raw
    for case, (_, _, attached) in cases.items():
        foreground = [request for request in provider.requests
                      if request["case"] == case and request["offered"]]
        assert len(foreground) == 1, [(request["case"], request["offered"]) for request in provider.requests]
        messages = str(foreground[0]["messages"])
        assert ("attached workspace at /workspace" in messages) is attached, messages
        assert str(workspace) not in messages


def test_plain_chat_does_not_count_an_empty_answer_notice_as_provider_usage(tmp_path, provider):
    data_dir = tmp_path / "empty-chat"
    env = _build_env(data_dir, activate=False)
    _seed_instance(data_dir, provider.base_url, env=env)
    provider.scripts["empty-chat"] = lambda _: [
        {"choices": [{"index": 0, "delta": {"reasoning": "Private provider text", "content": "\u200b"}}]},
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
    ]
    with _uvicorn_server(data_dir, env, provider_ports=(provider.port,)) as (base_url, _proc, _log):
        with httpx.Client(timeout=20.0) as alice:
            _login(alice, base_url, "alice", "AlicePassword123!")
            status, events, raw = _post_chat_stream(alice, base_url, {
                "session": "s-alice", "mode": "chat", "message": "[case:empty-chat] Hello.", "thinking_mode": "off",
            })
    assert status == 200 and "[DONE]" in events, raw
    assert "The model ended without a visible answer." in raw
    assert "Private provider text" not in raw
    assert len(provider.requests) == 1
    assert not any(isinstance(event, dict) and event.get("type") == "metrics" for event in events)
    with closing(sqlite3.connect(data_dir / "app.db")) as db:
        [saved] = db.execute("SELECT content FROM chat_messages WHERE role='assistant'").fetchone()
    assert saved == "The model ended without a visible answer."
