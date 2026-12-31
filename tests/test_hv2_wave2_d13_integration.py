"""Live D13 against the authenticated route, SQLite, and the real HTTP adapter."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("profile", ["main", "main-wrapped-compact"])
@pytest.mark.parametrize("case", ["I1", "I2", "I3", "I4", "P1"])
def test_live_d13(tmp_path, profile, case):
    import json
    (tmp_path / "settings.json").write_text(
        json.dumps({"preview_full_access": False, "external_untrusted_context_gate": True}),
        encoding="utf-8",
    )
    env = {**os.environ, "ODYSSEUS_DATA_DIR": str(tmp_path),
           "DATABASE_URL": f"sqlite:///{tmp_path / 'app.db'}",
           "AUTH_ENABLED": "true", "LOCALHOST_BYPASS": "false",
           "ODYSSEUS_CANONICAL_ENGINE_CANDIDATE": "true",
           # The probe runs this file as a script, so its imports need the
           # checkout on the path: the isolated CI lane passes no PYTHONPATH.
           "PYTHONPATH": str(ROOT)}
    result = subprocess.run(
        [sys.executable, "-B", str(Path(__file__).resolve()), profile, case],
        env=env, cwd=ROOT, capture_output=True, text=True, timeout=90,
    )
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-6000:]
    assert f"PASS {profile} {case}" in result.stdout


def probe(profile, case):
    import asyncio
    from contextlib import asynccontextmanager, closing
    from copy import deepcopy
    from dataclasses import replace
    from datetime import datetime
    from functools import wraps
    import hashlib
    import json
    import sqlite3
    from unittest.mock import MagicMock
    from uuid import uuid4

    import httpx
    from tests.helpers import gate08_offline

    gate08_offline.pytest_configure(None)
    if case == "I4":
        recovery = Path(os.environ["ODYSSEUS_DATA_DIR"]) / "prestart"
        recovery.mkdir()
        for phase, expected in (("prestart-admit", 28), ("prestart-resume", 0)):
            outcome = subprocess.run(
                [sys.executable, "-B", __file__, profile, phase],
                env={**os.environ, "ODYSSEUS_DATA_DIR": str(recovery),
                     "DATABASE_URL": f"sqlite:///{recovery / 'app.db'}"},
                timeout=25, capture_output=True, text=True,
            )
            assert outcome.returncode == expected, outcome.stdout[-1500:] + outcome.stderr[-3000:]
    sys.modules["fastembed"] = MagicMock()
    import app
    from core import database
    from src import llm_core
    from src.agent_runtime import invocation_holder
    from src.agent_runtime.authority import RequestAuthority
    from src.agent_runtime.durability.evidence import EffectEvidence
    from src.agent_runtime.durability.history_identity import rotate_restored_sessions
    from src.agent_runtime.durability.ownership import LocalDomainOwnership
    from src.agent_runtime.durability.sources import read_source_reference
    from src.agent_runtime.durability.store import ExecutionStore, StorageSettings
    from src.agent_runtime.live_d13 import D13Enrollment, D13Provider, enroll_live_d13
    from src.agent_runtime.project_authority import (
        add_project_member, bind_session_project, create_project, revoke_project_member,
    )
    from src.agent_runtime.runtime_selection import COMPACT_PREVIEW_MODE
    from src.context_projection import project_d13_snapshot
    from src.tool_policy import ToolPolicy
    from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
    from src.turn_contract import resolve_full_inventory_contract

    manager = app.app.state.session_manager
    auth = app.app.state.auth_manager
    if case != "prestart-resume":
        assert auth.setup("alice", "fixture-alice-password")
        assert auth.create_user("bob", "fixture-bob-password", is_admin=False)
    def included_routes(router):
        for route in router.routes:
            if hasattr(route, "original_router"):
                yield from included_routes(route.original_router)
            else:
                yield route

    route, = [route for route in included_routes(app.app) if getattr(route, "path", None) == "/api/chat_stream"]
    assert route.dependant.call is route.endpoint
    selected = None
    original = route.dependant.call

    @wraps(original)
    async def enrolled(request):
        if case == "prestart-resume":
            return await resume_prestart(request)
        if selected is None:
            return await original(request)
        with enroll_live_d13(selected):
            return await original(request)

    route.dependant.call = enrolled
    route.endpoint = enrolled
    path = Path(database.engine.url.database).resolve()
    effects = path.parent / "effects"
    effects.mkdir(exist_ok=True)
    ownership = LocalDomainOwnership.acquire(path, effects, enabled=True)
    store = ExecutionStore(
        database.engine.raw_connection, settings=StorageSettings("WAL", "FULL", 1000),
        ownership=ownership, evidence=EffectEvidence(effects), enabled=True,
        session_binding=lambda c, o, s: c.execute(
            "SELECT 1 FROM main.sessions WHERE id=? AND owner=?", (s, o)).fetchone() is not None,
    )
    calls, counts, holders, projections = [], [], [], []
    endpoint = "http://d13-scripted.test/v1"
    model = "d13-scripted-byte-model"
    contract = resolve_full_inventory_contract(schemas=[], policy=ToolPolicy())
    if profile == "main-wrapped-compact":
        contract = replace(contract, selection_mode=COMPACT_PREVIEW_MODE)

    real_holder = invocation_holder.ExecutionInvocationHolder

    class ObservedHolder(real_holder):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            holders.append(self)

    invocation_holder.ExecutionInvocationHolder = ObservedHolder
    import src.context_projection as context

    def observe_projection(snapshot, **kwargs):
        result = project_d13_snapshot(snapshot, **kwargs)
        projections.append((snapshot, result.manifest))
        return result

    context.project_d13_snapshot = observe_projection

    def count(body):
        # The scripted model has one token per UTF-8 byte of the full body.
        counts.append(body)
        return len(body)

    async def transport(request):
        assert request.method == "POST"
        assert str(request.url) == endpoint + "/chat/completions"
        assert request.headers["content-type"] == "application/json"
        assert request.content == counts[-1]
        calls.append(request.content)
        return httpx.Response(200, text=(
            'data: {"choices":[{"delta":{"content":"Scripted answer."},"finish_reason":"stop"}]}\n\n'
            'data: [DONE]\n\n'
        ))

    provider = D13Provider(endpoint, model, 100_000, 32, httpx.MockTransport(transport), count)
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,YWJj"}}
    metadata = {"attachments": [{"sha256": hashlib.sha256(b"abc").hexdigest(),
                                 "mime": "image/png", "size": 3}]}
    native_calls = [
        {"id": "a", "type": "function", "function": {"name": "fixture_lookup", "arguments": '{ "n": 1 }'}},
        {"id": "b", "type": "function", "function": {"name": "fixture_lookup", "arguments": "{}"}},
    ]
    protected_message = {"role": "user", "content": [{"type": "text", "text": "pixels"}, image]}
    restricted = {"trusted": False, "source": "external fixture", "tool_gate_untrusted": True,
                  "_tool_approval_chat_session_granted": True}

    def sql(command, args=()):
        with closing(sqlite3.connect(path)) as c, c:
            return c.execute(command, args).fetchall()

    def session(label, *, fixture=False, project=False, extra=(), enrolled_contract=None):
        nonlocal selected
        with database.SessionLocal() as db:
            db.add(database.Session(id=label, owner="alice", name="Fixture", model=model,
                                    endpoint_url=endpoint))
            db.commit()
        rows = [
            ("system", "fixture anchor", None), ("user", "same text", {}),
            ("user", "wrapper marker", restricted),
            ("assistant", "", {"tool_calls": native_calls, "reasoning_content": "fixture reasoning"}),
            ("tool", "result b", {"tool_call_id": "b"}),
            ("tool", "résultat a", {"tool_call_id": "a"}),
            ("user", json.dumps(protected_message["content"]), metadata),
            ("user", "/setup", {"source": "slash"}),
            ("user", "future occurrence", {}),
        ] if fixture else []
        rows.extend(extra)
        with database.SessionLocal() as db:
            for index, (role, body, meta) in enumerate(rows):
                db.add(database.ChatMessage(
                    id=f"{label}-{index}", session_id=label, role=role, content=body,
                    meta_data=None if meta is None else json.dumps(meta),
                    timestamp=datetime(2100 if fixture and index == 8 else 2025, 1, 1),
                ))
            db.commit()
        if project:
            with closing(sqlite3.connect(path)) as c, c:
                create_project(c, label, "bob", "Fixture")
                add_project_member(c, label, "alice")
                bind_session_project(c, label, label, "bob")
        refs = ()
        if fixture:
            authority = replace(RequestAuthority.empty(owner="alice", session_id=label),
                                project_id=label if project else None)
            with store.inspect_snapshot() as read:
                refs = tuple(read_source_reference(read, authority, f"{label}-{index}") for index in [4, 6])
        selected = D13Enrollment(store, "alice", label, provider, enrolled_contract or contract, refs)
        return selected

    def new_case(label, **kwargs):
        enrollment = session(label, **kwargs)
        calls.clear()
        counts.clear()
        holders.clear()
        projections.clear()
        return enrollment

    def query(label):
        return sql("SELECT id, role, content, metadata FROM chat_messages WHERE session_id=? ORDER BY timestamp,rowid",
                   (label,))

    async def resume_prestart(http_request):
        from core.models import ChatMessage
        from routes.chat_routes import _RequestOwnedStreamingResponse
        from routes.session_routes import _verify_session_owner
        from src.agent_runtime.authority import request_authority_for_http
        from src.agent_runtime.effect_log import EffectLog
        from src.agent_runtime.invocation import ExecutionInvocation
        from src.agent_runtime.journal import ActionJournal
        from src.agent_runtime.live_d13 import D13Request, consume_live_d13
        from src.auth_helpers import effective_user

        owner = effective_user(http_request)
        assert owner == "alice"
        identity = _verify_session_owner(http_request, "resume")
        enrollment = D13Enrollment(store, owner, "resume", provider, contract)
        authority = request_authority_for_http(http_request, "same text", owner=owner, session_id="resume")
        (old_envelope, old_authority), = sql("SELECT request_envelope,authority_ref FROM b2_attempts")
        assert old_authority != authority.request_id
        message_id = json.loads(old_envelope)["prepared"]["input_ref"]
        with store.inspect_snapshot() as read:
            source = read_source_reference(read, authority, message_id)
        binding = D13Request(enrollment, source, identity[1], "same text")
        interrupted, = store.reconcile_prior_executions(authority)
        admission = store.resume_unstarted(authority, interrupted, binding.prepared, request=http_request)
        assert admission.created and admission.cursor.generation == 2
        # A fresh same-session row is visible only if capture occurs after resume.
        manager.add_message("resume", ChatMessage("assistant", "Observed after explicit resume."))
        journal = ActionJournal(effects=EffectLog(uuid4().hex, directory=effects))
        invocation = ExecutionInvocation(journal, authority, endpoint_url=endpoint, model=model)
        holder = ObservedHolder(store, admission, invocation, d13_request=binding)
        return _RequestOwnedStreamingResponse(
            consume_live_d13(holder, manager, policy=ToolPolicy()), media_type="text/event-stream",
        )

    def require_refusal(response, label, *, entered=False, submitted=0, cleanup=None,
                        state="interrupted"):
        assert response.status_code == 200, response.text
        assert "event: error" in response.text, response.text
        assert "fallback_eligible\":false" in response.text
        assert "Scripted answer." not in response.text and "[DONE]" not in response.text
        assert len(calls) == submitted
        assert all(row[0].startswith(f"{label}-") for row in query(label) if row[1] == "assistant")
        states = sql("SELECT state FROM b2_executions WHERE session_id=?", (label,))
        assert states == [(state,)] if entered else states == [], (label, states)
        assert not sql("SELECT 1 FROM b2_result_saves WHERE session_id=?", (label,))
        assert "projection_id" not in response.text
        if cleanup is not None:
            receipt, = holders[-1].round_receipts
            assert (receipt.exit_disposition, receipt.cleanup_disposition) == cleanup, receipt

    async def run():
        nonlocal selected
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app.app),
                                     base_url="http://testserver") as client, \
                   httpx.AsyncClient(transport=httpx.ASGITransport(app=app.app),
                                     base_url="http://testserver") as bob:
            for c, name in ((client, "alice"), (bob, "bob")):
                assert (await c.post("/api/auth/login", json={
                    "username": name, "password": f"fixture-{name}-password",
                })).status_code == 200

            async def post(label, message="same text", **fields):
                return await client.post("/api/chat_stream",
                                         data={"session": label, "message": message, "mode": "agent", **fields})

            if case == "prestart-admit":
                new_case("resume")
                admit = store.admit
                def stop_after_admission(*args):
                    assert admit(*args).created
                    os._exit(28)
                store.admit = stop_after_admission
                await post("resume")
                raise AssertionError("Pre-start interruption did not occur")
            elif case == "prestart-resume":
                response = await post("resume")
                assert "Scripted answer." in response.text and len(calls) == 1, response.text
                snapshot, manifest = projections[0]
                assert len(snapshot["records"]) == 2 and snapshot["current_request_index"] == 0
                assert manifest.projected_source_indices == [0, 1]
                assert json.loads(calls[0])["messages"][-1]["content"] == "Observed after explicit resume."
                assert sql("SELECT state,generation FROM b2_executions") == [("closed", 2)]
            elif case == "I1":
                new_case("valid", fixture=True, project=True)
                before = query("valid")
                response = await post("valid")
                assert response.status_code == 200 and "Scripted answer." in response.text, response.text
                assert "[DONE]" in response.text and len(calls) == 1
                payload = json.loads(calls[0])
                assert payload["model"] == model and payload["max_tokens"] == provider.output_reserve
                assert payload["messages"][1:] == [
                    {"role": "system", "content": "fixture anchor"},
                    {"role": "user", "content": "same text"},
                    {"role": "user", "content": "wrapper marker"},
                    {"role": "assistant", "content": "", "tool_calls": native_calls,
                     "reasoning_content": "fixture reasoning"},
                    {"role": "tool", "content": "result b", "tool_call_id": "b"},
                    {"role": "tool", "content": "résultat a", "tool_call_id": "a"},
                    protected_message,
                    {"role": "user", "content": "same text"},
                    {"role": "user", "content": "future occurrence"},
                ]
                snapshot, manifest = projections[0]
                current = snapshot["current_request_index"]
                assert current == 8 and snapshot["protected_indices"] == [4, 6]
                assert snapshot["records"][current]["reference"]["message_id"] == holders[0].d13_request.source.message_id
                assert manifest.projected_source_indices == [0, 1, 2, 3, 4, 5, 6, 8, 9]
                assert manifest.projected_tokens == len(calls[0])
                assert manifest.snapshot_digest == snapshot["snapshot_digest"]
                assert query("valid")[:8] == before[:8] and query("valid")[-1] == before[-1]
                assert sql("SELECT state FROM b2_executions WHERE session_id='valid'") == [("closed",)]
                assert sql("SELECT 1 FROM b2_result_saves WHERE session_id='valid'") == [(1,)]

                for label, blocks in (
                    ("alias", [{**image, "attachment_id": "a", "id": "b"}]),
                    ("duplicate", [{**image, "attachment_id": "a"}] * 2),
                ):
                    detached = deepcopy(snapshot)
                    record = detached["records"][6]
                    record["body"] = json.dumps(blocks)
                    record["metadata"] = {"attachments": []}
                    record["message"]["content"] = blocks
                    def fixture_digest(value):
                        return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                                         ensure_ascii=False).encode()).hexdigest()
                    ref = record["reference"]
                    ref["content_digest"] = fixture_digest({
                        "version": 1, "owner": ref["owner"], "session_id": ref["session_id"],
                        "message_id": ref["message_id"], "revision": None, "role": "user",
                        "content": record["body"], "metadata": record["metadata"],
                    })
                    detached["snapshot_digest"] = fixture_digest({
                        key: value for key, value in detached.items() if key != "snapshot_digest"
                    })
                    assert not project_d13_snapshot(
                        detached, input_budget=100, measure_input_tokens=len,
                    ).blocked
                    new_case(label, extra=[("user", json.dumps(blocks), {"attachments": []})])
                    assert (await post(label, snapshot=json.dumps(detached))).status_code == 409
                    assert not calls and not counts
                    require_refusal(await post(label), label, entered=True)
                    assert not projections and not counts
                new_case("missing", extra=[("user", "bytes omitted", metadata)])
                require_refusal(await post("missing"), "missing", entered=True)
                assert not projections and not counts
                new_case("replay", extra=[("assistant", "partial", {"tool_events": [{"tool": "fixture"}]})])
                require_refusal(await post("replay"), "replay", entered=True)
                new_case("detached")
                assert (await post("detached", snapshot="{}", current_request_id="substituted")).status_code == 409
                assert not calls and not query("detached")
                assert (await bob.post("/api/chat_stream", data={
                    "session": "detached", "message": "same text", "mode": "agent",
                })).status_code == 403

            elif case == "I2":
                for stage, mutation in [
                    ("slot", "append"), ("slot", "replace"), ("slot", "wrong-project"),
                    ("headers", "reorder"), ("headers", "remove"), ("headers", "revision"),
                    ("headers", "revoke"), ("headers", "cancel"), ("headers", "storage"),
                    ("headers", "missing-header-setup"),
                ]:
                    label = f"{stage}-{mutation}"
                    new_case(label, fixture=True, project=True)
                    baseline = query(label)
                    ready, release = asyncio.Event(), asyncio.Event()
                    real_headers, real_slot = llm_core.apply_kimi_code_headers_async, llm_core._local_model_slot

                    async def barrier():
                        ready.set()
                        await release.wait()

                    async def headers(client, headers, url):
                        if stage == "headers":
                            await barrier()
                            if mutation == "missing-header-setup":
                                raise RuntimeError("private setup error")
                        return await real_headers(client, headers, url)

                    @asynccontextmanager
                    async def slot(*args):
                        async with real_slot(*args):
                            if stage == "slot":
                                await barrier()
                            yield

                    llm_core.apply_kimi_code_headers_async = headers
                    llm_core._local_model_slot = slot
                    pending = asyncio.create_task(post(label))
                    try:
                        await asyncio.wait_for(ready.wait(), 5)
                        before = query(label)
                        current = holders[-1].d13_request.source.message_id
                        if mutation == "append":
                            sql("INSERT INTO chat_messages SELECT ?,session_id,role,content,timestamp,metadata "
                                "FROM chat_messages WHERE id=?", (uuid4().hex, current))
                        elif mutation == "replace":
                            with closing(sqlite3.connect(path)) as c, c:
                                row = c.execute("SELECT * FROM chat_messages WHERE id=?", (current,)).fetchone()
                                c.execute("DELETE FROM chat_messages WHERE id=?", (current,))
                                c.execute("INSERT INTO chat_messages VALUES (?,?,?,?,?,?)", row)
                        elif mutation == "reorder":
                            sql("UPDATE chat_messages SET timestamp='2024-01-01' WHERE id=?", (f"{label}-1",))
                        elif mutation == "remove":
                            sql("DELETE FROM chat_messages WHERE id=?", (f"{label}-4",))
                        elif mutation == "revision":
                            sql("UPDATE projects SET revision=revision+1 WHERE id=?", (label,))
                        elif mutation == "revoke":
                            with closing(sqlite3.connect(path)) as c, c:
                                revoke_project_member(c, label, "alice")
                        elif mutation == "wrong-project":
                            sql("DELETE FROM session_projects WHERE session_id=?", (label,))
                        elif mutation == "storage":
                            real_inspect = store.inspect_snapshot
                            def fail_read():
                                raise sqlite3.OperationalError("private storage error")
                            store.inspect_snapshot = fail_read
                        elif mutation == "cancel":
                            owner_task = holders[-1]._owner_task
                            owner_task.cancel()
                        after = query(label)
                        release.set()
                        if mutation == "cancel":
                            await asyncio.gather(pending, return_exceptions=True)
                            assert holders[-1].round_receipts[0].cleanup_disposition == "CLEAN"
                            assert not calls and not sql("SELECT 1 FROM b2_result_saves WHERE session_id=?", (label,))
                        else:
                            response = await pending
                            assert "private " not in response.text
                            require_refusal(response, label, entered=True, cleanup=(
                                "FAILED", "UNKNOWN" if mutation == "missing-header-setup" else "CLEAN",
                            ))
                        assert query(label) == after
                        if mutation in {"revision", "revoke", "wrong-project", "cancel", "storage",
                                        "missing-header-setup"}:
                            assert before == after and before[:8] == baseline[:8]
                    finally:
                        release.set()
                        await asyncio.gather(pending, return_exceptions=True)
                        llm_core.apply_kimi_code_headers_async, llm_core._local_model_slot = real_headers, real_slot
                        if mutation == "storage":
                            store.inspect_snapshot = real_inspect

                def model_count(body):
                    counts.append(body)
                    # Qualified scripted rule with schema and media charges.
                    payload = json.loads(body)
                    return 70 + len(payload["messages"]) + 5 * len(payload.get("tools", ()))

                for label, cap, counter, expected in (
                    ("equal", 72, model_count, True), ("over", 71, model_count, False),
                    ("unknown", 72, lambda body: None, False),
                    ("changed", 72, lambda body: model_count(body) + (len(counts) > 1), False),
                ):
                    selected = new_case(label)
                    selected = replace(selected, provider=replace(
                        provider, context_window=cap + provider.output_reserve, count_input=counter,
                    ))
                    response = await post(label)
                    if expected:
                        assert len(calls) == 1 and "[DONE]" in response.text, response.text
                        assert projections[0][1].projected_tokens == cap
                    else:
                        require_refusal(response, label, entered=True)
                notes = next(s for s in FUNCTION_TOOL_SCHEMAS if s["function"]["name"] == "manage_notes")
                tools = resolve_full_inventory_contract(schemas=[notes], policy=ToolPolicy())
                selected = new_case("schema-charge", enrolled_contract=replace(
                    tools, selection_mode=contract.selection_mode,
                ))
                selected = replace(selected, provider=replace(
                    provider, context_window=74 + provider.output_reserve, count_input=model_count,
                ))
                response = await post("schema-charge", "Create a note titled Fixture with content Fixture.")
                require_refusal(response, "schema-charge", entered=True)
                assert len(json.loads(counts[-1])["tools"]) == 1

            elif case == "I3":
                from src.tool_capabilities import ToolRunSecurityContext
                from src import tool_execution

                observed = []
                execute = tool_execution.execute_tool_block
                async def observe_dispatch(block, **kwargs):
                    security = kwargs["security_context"]
                    assert isinstance(security, ToolRunSecurityContext)
                    observed.append((security.external_untrusted_context_seen, security.approval_gate_bypassed,
                                     security.decision_for(block.tool_type, block.content).allowed))
                    return await execute(block, **kwargs)
                tool_execution.execute_tool_block = observe_dispatch
                notes = next(s for s in FUNCTION_TOOL_SCHEMAS if s["function"]["name"] == "manage_notes")
                notes_contract = resolve_full_inventory_contract(schemas=[notes], policy=ToolPolicy())
                notes_contract = replace(notes_contract, selection_mode=contract.selection_mode)
                selected = new_case("gate", enrolled_contract=notes_contract,
                                    extra=[("user", "shed this wrapper", restricted)])
                async def proposal(request):
                    assert request.content == counts[-1]
                    calls.append(request.content)
                    payload = json.loads(request.content)
                    assert [tool["function"]["name"] for tool in payload["tools"]] == ["manage_notes"]
                    assert "shed this wrapper" not in request.content.decode()
                    return httpx.Response(200, text='data: ' + json.dumps({"choices": [{
                        "delta": {"tool_calls": [{"index": 0, "id": "script-call", "type": "function",
                            "function": {"name": "manage_notes", "arguments": json.dumps({
                                "action": "add", "title": "Fixture", "content": "Fixture",
                            })}}]}, "finish_reason": "tool_calls",
                    }]}) + '\n\ndata: [DONE]\n\n')

                def charge(body):
                    counts.append(body)
                    return 70 + len(json.loads(body)["messages"])
                selected = replace(selected, provider=replace(
                    provider, context_window=72 + provider.output_reserve,
                    transport=httpx.MockTransport(proposal), count_input=charge,
                ))
                response = await post("gate", "Create a note titled Fixture with content Fixture.")
                require_refusal(response, "gate", entered=True, submitted=1)
                assert observed == [(True, False, False)], observed
                assert not sql("SELECT 1 FROM b2_operations")
                assert not sql("SELECT 1 FROM notes WHERE title='Fixture'")
                from unittest.mock import AsyncMock
                from src.tool_approvals import tool_approval_store
                from src.tool_capabilities import capabilities_for_action
                from src.tool_types import ToolBlock

                authority = holders[-1].authority
                body = json.dumps({"action": "add", "title": "Fixture", "content": "Fixture"})
                pending = tool_approval_store.create(
                    owner="alice", session_id="gate", origin_run_id=holders[-1].journal_invocation_id,
                    tool_name="manage_notes", content=body, workspace=None,
                    external_untrusted_context_seen=True,
                    capabilities=capabilities_for_action("manage_notes", body),
                    request_authority=authority, exact_only=True,
                )
                refused = await post("gate", tool_approval_id=pending.approval_id, tool_approval_decision="approve")
                assert refused.status_code == 409 and len(calls) == 1
                assert tool_approval_store.peek(pending.approval_id) == pending
                exact = tool_approval_store.consume(
                    pending.approval_id, owner="alice", session_id="gate", decision="approve",
                    allow_continuation=False,
                )
                assert exact is not None
                effect = AsyncMock(return_value=("fixture dispatch", {"exit_code": 0}))
                tool_execution._execute_tool_block_impl = effect
                for expected_count in (1, 1):
                    _, result = await execute(ToolBlock(pending.tool_name, pending.content),
                                              owner="alice", session_id="gate",
                                              security_context=ToolRunSecurityContext(
                                                  external_untrusted_context_seen=True,
                                              ),
                                              request_authority=authority, exact_approval=exact)
                    assert effect.await_count == expected_count
                assert result.get("blocked") is True

            elif case == "I4":
                for kind in ("restore", "route-incarnation", "stale-attempt", "register", "transport",
                             "cleanup", "timeout"):
                    selected = new_case(kind)
                    real_headers = llm_core.apply_kimi_code_headers_async
                    async def mutate(client, headers, url):
                        if kind == "restore":
                            with closing(sqlite3.connect(path)) as c, c:
                                rotate_restored_sessions(c)
                        elif kind == "route-incarnation":
                            sql("UPDATE sessions SET incarnation=? WHERE id=?", (uuid4().hex, kind))
                        elif kind == "stale-attempt":
                            holder = holders[-1]
                            store.cancel(holder.cursor, holder.admission.ticket, reason_ref="fixture_cancel")
                        return await real_headers(client, headers, url)
                    llm_core.apply_kimi_code_headers_async = mutate
                    if kind == "register":
                        original_capture = ObservedHolder.capture_d13
                        def reject_registration(self, *args):
                            snapshot, register, recheck = original_capture(self, *args)
                            def reject(task):
                                register(task)
                                raise RuntimeError("registration fixture")
                            return snapshot, reject, recheck
                        ObservedHolder.capture_d13 = reject_registration
                    if kind in {"transport", "cleanup", "timeout"}:
                        class FailedClose(httpx.AsyncByteStream):
                            async def __aiter__(self):
                                yield b'data: {"choices":[{"delta":{"content":"Scripted answer."},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
                            async def aclose(self):
                                raise OSError("cleanup fixture")
                        async def failed_transport(request):
                            calls.append(request.content)
                            if kind == "cleanup":
                                return httpx.Response(200, stream=FailedClose())
                            if kind == "timeout":
                                raise httpx.ReadTimeout("no first event")
                            raise httpx.ConnectError("connection fixture")
                        selected = replace(selected, provider=replace(
                            provider, transport=httpx.MockTransport(failed_transport),
                        ))
                    try:
                        require_refusal(await post(kind), kind, entered=True,
                                        submitted=int(kind in {"transport", "cleanup", "timeout"}),
                                        cleanup=("FAILED", "FAILED" if kind == "cleanup" else
                                                 "UNKNOWN" if kind in {"transport", "timeout"} else "CLEAN"),
                                        state="active" if kind == "stale-attempt" else "interrupted")
                        if kind == "stale-attempt":
                            assert sql("SELECT cancel_requested FROM b2_executions WHERE session_id=?",
                                       (kind,)) == [(1,)]
                            assert "failure_record_acknowledgment_unavailable" in holders[-1].hazards
                    finally:
                        llm_core.apply_kimi_code_headers_async = real_headers
                        if kind == "register":
                            ObservedHolder.capture_d13 = original_capture

                new_case("unsupported")
                selected = replace(selected, provider=replace(provider, transport=httpx.AsyncHTTPTransport()))
                require_refusal(await post("unsupported"), "unsupported", entered=True)
                new_case("off")
                os.environ.pop("ODYSSEUS_CANONICAL_ENGINE_CANDIDATE")
                require_refusal(await post("off"), "off")
                assert not query("off")
                os.environ["ODYSSEUS_CANONICAL_ENGINE_CANDIDATE"] = "true"

                # The flag and a caller-controlled field cannot enroll an ordinary request.
                new_case("ordinary")
                selected = None
                import routes.chat_routes as routes
                routes._clear_orphaned_session_endpoint = lambda *args, **kwargs: False
                routes._post_response_extraction_allowed = lambda **kwargs: False
                async def ordinary(*args, **kwargs):
                    yield 'data: {"delta":"Ordinary answer."}\n\n'
                    yield "data: [DONE]\n\n"
                llm_core.stream_llm = ordinary
                response = await post("ordinary", live_d13="true", no_memory="true")
                assert "Ordinary answer." in response.text, response.text
                assert not holders and not calls and not sql("SELECT 1 FROM b2_executions WHERE session_id='ordinary'")

            elif case == "P1":
                for label, frame in (("broken-json", "{broken-json"),
                                     ("non-object", '"unexpected text"')):
                    new_case(label)
                    async def malformed_transport(request, frame=frame):
                        calls.append(request.content)
                        return httpx.Response(200, text=(
                            'data: {"choices":[{"delta":{"content":"Scripted answer."},'
                            '"finish_reason":"stop"}]}\n\n'
                            f'data: {frame}\n\n'
                            'data: [DONE]\n\n'
                        ))
                    selected = replace(selected, provider=replace(
                        provider, transport=httpx.MockTransport(malformed_transport),
                    ))
                    require_refusal(await post(label), label, entered=True, submitted=1,
                                    cleanup=("FAILED", "UNKNOWN"))
                    assert holders[-1].completion_decision is None

                new_case("keepalive")
                async def keepalive_transport(request):
                    calls.append(request.content)
                    return httpx.Response(200, text=(
                        ': provider heartbeat\n\n'
                        'event: message\n'
                        'id: fixture-event\n'
                        'data: \n\n'
                        'data: {"choices":[]}\n\n'
                        'data: {"choices":[{"delta":{"content":"Scripted answer."},'
                        '"finish_reason":"stop"}]}\n\n'
                        'data: [DONE]\n\n'
                    ))
                selected = replace(selected, provider=replace(
                    provider, transport=httpx.MockTransport(keepalive_transport),
                ))
                response = await post("keepalive")
                assert "Scripted answer." in response.text and "[DONE]" in response.text
                assert len(calls) == 1
                assert sql("SELECT state FROM b2_executions WHERE session_id='keepalive'") == [("closed",)]
                assert sql("SELECT 1 FROM b2_result_saves WHERE session_id='keepalive'") == [(1,)]

    if case != "prestart-resume":
        assert not sql("SELECT 1 FROM sqlite_master WHERE name='b2_executions'")
    store.initialize()
    asyncio.run(run())
    print(f"PASS {profile} {case}")


if __name__ == "__main__":
    probe(*sys.argv[1:])
