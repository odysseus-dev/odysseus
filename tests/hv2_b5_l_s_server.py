"""Real Uvicorn host for B5-L-S serving qualification (test-only).

Run: ``python -B -m tests.hv2_b5_l_s_server <data-dir> <port>`` with the
environment from ``tests.test_hv2_b5_l_s_runtime.server_env``.

The production application, lifespan, F-02 native lifecycle, canonical engine,
holder, arbiter and SQLite writer run unchanged. Like the D13 harness, this
module installs the ingress itself: production code has no native enrollment
issuer. The provider is a deterministic offline script and the network is
refused. Writer gates let the test hold a native write at an exact point.
"""
from __future__ import annotations

import asyncio
from contextlib import aclosing, closing
import json
from pathlib import Path
import signal
import sys
import threading
import time

from fastapi import Request
from fastapi.responses import JSONResponse


def rss_kib() -> int:
    with open("/proc/self/status") as status:
        for line in status:
            if line.startswith("VmRSS:"):
                return int(line.split()[1])
    return 0


def build(path: Path):
    import pytest
    from starlette.requests import Request as BareRequest

    import app as application
    from core import database
    from core.models import ChatMessage
    from routes.chat_routes import _RequestOwnedStreamingResponse
    from src import llm_core
    from src.agent_runtime import document_creation
    from src.agent_runtime.authority import request_authority_for_http
    from src.agent_runtime.canonical_engine import event
    from src.agent_runtime.canonical_selection import candidate_enrollment
    from src.agent_runtime.completion import with_completion_gate
    from src.agent_runtime.durability.sources import read_source_reference
    from src.agent_runtime.native_lifecycle import NativeArbitrationConfig
    from src.agent_runtime.outcome import OutcomeReader
    from src.agent_runtime.project_authority import (
        add_project_member, bind_session_project, create_project, revoke_project_member,
    )
    from src.agent_runtime.resource_arbitration import ArbitrationLimits
    from tests.test_hv2_integration_canonical_runtime import (
        DOCUMENT_ARGS, DOCUMENT_REQUEST, create_holder, engine, finalize, options,
    )

    patch = pytest.MonkeyPatch()

    async def no_op(*args, **kwargs):
        pass

    async def model(**request):
        if any(message["role"] == "tool" for message in request["messages"]):
            yield event({"delta": "Created."})
        else:
            yield event({"type": "tool_calls", "calls": [
                {"id": "served-create", "name": "create_document", "arguments": DOCUMENT_ARGS},
            ]})
        yield "data: [DONE]\n\n"

    patch.setattr(application.mcp_manager, "connect_all_enabled", no_op)
    patch.setattr(application.task_scheduler, "ensure_defaults", no_op)
    patch.setattr("src.builtin_mcp.register_builtin_servers", no_op)
    patch.setattr("src.process_reaper.reap_orphans_at_startup", no_op)
    patch.setattr(llm_core, "stream_llm", model)

    # Writer gates: hold the native writer of a named turn before or after commit.
    gates: dict[str, dict] = {}
    request_keys: dict[str, str] = {}
    real_commit = document_creation.commit_document_creation

    def gate(key):
        return gates.setdefault(key, {"mode": None, "hold": 120.0, "entered": threading.Event(),
                                      "release": threading.Event(), "release_after": threading.Event(),
                                      "committed": threading.Event(), "thread": None})

    def commit(prepared):
        key = request_keys.get(prepared.authority.request_id)
        state = gates.get(key)
        if state is None or state["mode"] is None:
            return real_commit(prepared)
        state["thread"] = threading.current_thread().name
        state["entered"].set()
        if state["mode"] in ("before", "both"):
            state["release"].wait(state["hold"])
        result = real_commit(prepared)
        state["committed"].set()
        if state["mode"] in ("after", "both"):
            state["release_after"].wait(state["hold"])
        return result

    patch.setattr(document_creation, "commit_document_creation", commit)

    server = application.app
    limits = ArbitrationLimits(2, 2, 1, 1)
    server.state._native_arbitration_config = NativeArbitrationConfig(path / "effects", limits, 1000)
    manager = application.session_manager

    def lifecycle():
        return server.state._native_arbitration

    async def setup(request: Request):
        body = await request.json()
        for item in body["sessions"]:
            manager.create_session(item["id"], "Test", "http://inert", "model", owner=item["owner"])
        with closing(database.engine.raw_connection()) as raw:
            for item in body["sessions"]:
                project_owner = item.get("project_owner") or item["owner"]
                if raw.execute("SELECT 1 FROM projects WHERE id=?", (item["project"],)).fetchone() is None:
                    create_project(raw, item["project"], project_owner, item["project"])
                if project_owner != item["owner"]:
                    add_project_member(raw, item["project"], item["owner"])
                bind_session_project(raw, item["id"], item["project"], item["owner"])
            raw.commit()
        return JSONResponse({"ok": True})

    async def message(request: Request):
        body = await request.json()
        chat = ChatMessage("user", DOCUMENT_REQUEST, {"project_id": body["project"], "trusted": True})
        manager.add_message(body["session"], chat)
        return JSONResponse({"source_id": chat.metadata["_db_id"]})

    def native_turn(key, owner, session, project, source_id):
        async def turn(binding):
            # Authority is resolved here, on the worker, after admission.
            store = binding.store
            nonlocal source_id
            if source_id is None:
                chat = ChatMessage("user", DOCUMENT_REQUEST, {"project_id": project, "trusted": True})
                manager.add_message(session, chat)
                source_id = chat.metadata["_db_id"]
            bare = BareRequest({"type": "http", "headers": []})
            bare.state.current_user = owner
            authority = request_authority_for_http(bare, DOCUMENT_REQUEST, owner=owner, session_id=session,
                                                   project_id=project)
            with store.inspect_snapshot() as raw:
                source = read_source_reference(raw, authority, source_id)
            holder = create_holder(store, store.evidence, owner=owner, session_id=session, submit_key=key,
                                   authority=authority, document_source=source, _native_arbitration=binding)
            request_keys[authority.request_id] = key
            task = asyncio.current_task()
            yield "data: " + json.dumps({"type": "hv2_owner", "thread": threading.current_thread().name,
                                         "owner_task": id(task), "loop": id(task.get_loop())}) + "\n\n"
            outcome = OutcomeReader()
            prepared = with_completion_gate(engine, holder=holder)
            with candidate_enrollment():
                async with aclosing(prepared(**options(
                    holder, messages=[{"role": "user", "content": DOCUMENT_REQUEST}],
                ))) as stream:
                    async for chunk in stream:
                        outcome.feed(chunk)
                        yield chunk
            answer = outcome.finish().answer
            decision = holder.completion_decision
            if decision is not None and decision.can_complete and answer:
                await finalize(holder, manager, key=f"result-{key}", content=answer)
                # Reported only after the durable result is finalized.
                yield "event: hv2-final\ndata: " + json.dumps({"key": key}) + "\n\n"
            else:
                yield "event: hv2-unfinalized\ndata: " + json.dumps({
                    "key": key, "answer": bool(answer),
                    "decision": decision.to_dict() if decision is not None else None,
                }) + "\n\n"
        return turn

    async def native(request: Request, key: str):
        body = await request.json()
        turn = native_turn(key, body["owner"], body["session"], body["project"], body.get("source_id"))
        if body.get("gate"):
            gate(key)["mode"] = body["gate"]
            gate(key)["hold"] = float(body.get("hold", 120))
        return _RequestOwnedStreamingResponse(lifecycle().stream(turn), media_type="text/event-stream")

    async def stream(request: Request, key: str):
        count = int(request.query_params.get("n", "10"))
        delay = int(request.query_params.get("delay_ms", "0")) / 1000
        block = int(request.query_params.get("sync_block_ms", "0")) / 1000

        async def turn(_binding):
            yield "data: " + json.dumps({"type": "hv2_owner", "thread": threading.current_thread().name}) + "\n\n"
            if block:
                time.sleep(block)  # a controlled blocking operation on the worker thread
            for index in range(count):
                if delay:
                    await asyncio.sleep(delay)
                yield "data: " + json.dumps({"seq": index, "t": time.monotonic()}) + "\n\n"
            yield "data: [DONE]\n\n"

        return _RequestOwnedStreamingResponse(lifecycle().stream(turn), media_type="text/event-stream")

    async def block_asgi(request: Request):
        # Control experiment only: the same blocking call on the ASGI loop.
        time.sleep(int(request.query_params.get("ms", "0")) / 1000)
        return JSONResponse({"ok": True})

    async def release(request: Request, key: str):
        phase = request.query_params.get("phase", "before")
        gate(key)["release_after" if phase == "after" else "release"].set()
        return JSONResponse({"ok": True})

    async def revoke(request: Request):
        body = await request.json()
        with closing(database.engine.raw_connection()) as raw:
            revoke_project_member(raw, body["project"], body["member"])
            raw.commit()
        return JSONResponse({"ok": True})

    async def state(request: Request):
        native_state = lifecycle()
        result = {"threads": sorted(thread.name for thread in threading.enumerate()), "rss_kib": rss_kib(),
                  "gates": {key: {"entered": value["entered"].is_set(), "committed": value["committed"].is_set(),
                                  "thread": value["thread"]} for key, value in gates.items()}}
        if native_state is not None:
            arbiter = native_state.binding.arbiter
            with native_state._lock:
                owners = len(native_state._owners)
            result.update(pool=native_state.serving.snapshot(), pending=arbiter.pending_count,
                          leases=len(arbiter.unresolved_leases), owners=owners)
        with closing(database.engine.raw_connection()) as raw:
            names = {row[0] for row in raw.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "b2_operations" in names:
                result["counts"] = [raw.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                                    for table in ("documents", "document_versions", "b2_document_creations")]
                result["operations"] = [list(row) for row in raw.execute(
                    "SELECT grant_seq IS NOT NULL, entry_seq IS NOT NULL, evidence_refs IS NOT NULL"
                    " FROM b2_operations ORDER BY rowid")]
        return JSONResponse(result)

    server.add_api_route("/hv2-test/setup", setup, methods=["POST"])
    server.add_api_route("/hv2-test/message", message, methods=["POST"])
    server.add_api_route("/hv2-test/native/{key}", native, methods=["POST"])
    server.add_api_route("/hv2-test/stream/{key}", stream, methods=["POST"])
    server.add_api_route("/hv2-test/block-asgi", block_asgi, methods=["POST"])
    server.add_api_route("/hv2-test/release/{key}", release, methods=["POST"])
    server.add_api_route("/hv2-test/revoke", revoke, methods=["POST"])
    server.add_api_route("/hv2-test/state", state, methods=["GET"])
    return application, patch


def main(path: Path, port: int) -> int:
    import uvicorn

    application, patch = build(path)
    config = uvicorn.Config(application.app, host="127.0.0.1", port=port, log_level="warning",
                            timeout_graceful_shutdown=30)
    server = uvicorn.Server(config)
    handle_exit = server.handle_exit

    def on_signal(signum, frame):
        # Mirrors app.py's __main__ hook: start runtime shutdown before uvicorn waits.
        asyncio.get_running_loop().call_soon_threadsafe(application._begin_runtime_shutdown)
        handle_exit(signum, frame)

    server.handle_exit = on_signal
    # uvicorn re-raises a captured signal after graceful shutdown, restoring
    # the previous handler first. Record it so the exit report is written.
    received = []
    signal.signal(signal.SIGTERM, lambda signum, frame: received.append(signum))
    began = time.monotonic()
    try:
        server.run()
    finally:
        patch.undo()
    state = application.app.state
    runtime = getattr(state, "_runtime_shutdown_task", None)
    native = getattr(state, "_native_arbitration", None)
    report = {
        "exit_seconds": time.monotonic() - began,
        "reraised_signals": received,
        "runtime_unresolved": runtime.result() if runtime is not None and runtime.done()
        and not runtime.cancelled() and runtime.exception() is None else None,
        "native_retained": native is not None,
        "alive_workers": native.serving.alive_workers if native is not None else 0,
        "caller_threads": sorted(thread.name for thread in threading.enumerate()
                                 if thread.name.startswith("hv2-native-caller-")),
    }
    (path / "exit.json").write_text(json.dumps(report))
    return 0


if __name__ == "__main__":
    # The repository's offline guard: refuse every non-loopback connection.
    from tests.helpers.gate08_offline import pytest_configure

    pytest_configure(None)
    sys.exit(main(Path(sys.argv[1]), int(sys.argv[2])))
