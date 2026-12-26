"""OPT-04 regressions: create_document direct authority vs exact-approval refusal and valid continuations."""
from __future__ import annotations

from dataclasses import replace
import json

import pytest

from src.prompt_security import untrusted_context_message
from src.agent_runtime.authority import (
    OperationGrant,
    bind_request_authority,
    create_request_authority,
)
from src.tool_approvals import ToolApprovalStore
from src.tool_capabilities import ToolRunSecurityContext, capabilities_for_action
from src.tool_execution import execute_tool_block
from src.tool_types import ToolBlock


@pytest.mark.asyncio
async def test_opt04_clean_create_document_executes_without_exact_approval(monkeypatch, tmp_path):
    monkeypatch.setenv("ODYSSEUS_HELD_NATIVE_AUTHORITY_ENABLED", "1")
    monkeypatch.setattr("src.tool_execution._owner_is_admin", lambda owner: True)

    async def fake_impl(block, **kw):
        return f"create_document: Plan", {
            "id": "doc-1",
            "title": "Plan",
            "language": "markdown",
            "exit_code": 0,
            "output": "Created document Plan",
        }

    monkeypatch.setattr("src.tool_execution._execute_tool_block_impl", fake_impl)

    client_msg = untrusted_context_message("client runtime context", "surface=odysseus-web", arm_tool_gate=False)
    ctx = ToolRunSecurityContext()
    ctx.observe_messages([client_msg])
    assert ctx.external_untrusted_context_seen is False

    authority = create_request_authority("Create a document titled Plan", owner="alice", session_id="sess-1")
    payload = "Plan\nmarkdown\nHello world"
    with bind_request_authority(authority):
        desc, result = await execute_tool_block(
            ToolBlock("create_document", payload),
            owner="alice",
            session_id="sess-1",
            security_context=ctx,
        )
    assert result.get("exit_code") == 0
    assert result.get("blocked") is not True


@pytest.mark.asyncio
async def test_document_result_description_uses_title_not_structured_body(monkeypatch):
    monkeypatch.setattr("src.tool_execution._owner_is_admin", lambda owner: True)

    async def inert_document(*_args, **_kwargs):
        return {"title": "Synthetic Draft", "output": "created", "exit_code": 0}

    monkeypatch.setattr("src.tool_execution._document_tool_dispatch", inert_document)
    authority = create_request_authority(
        "Create a document titled Synthetic Draft", owner="alice", session_id="session-1",
    )
    body = "private synthetic body marker"
    with bind_request_authority(authority):
        description, result = await execute_tool_block(
            ToolBlock("create_document", json.dumps({"title": "Synthetic Draft", "content": body})),
            owner="alice", session_id="session-1", request_authority=authority,
            security_context=ToolRunSecurityContext(),
        )
    assert result["exit_code"] == 0
    assert description == "create_document: Synthetic Draft"
    assert body not in description


@pytest.mark.asyncio
async def test_opt04_live_policy_blocks_foreground_document_approval(monkeypatch):
    from src import settings

    monkeypatch.setenv("ODYSSEUS_HELD_NATIVE_AUTHORITY_ENABLED", "1")
    original_setting = settings.get_setting

    def get_setting(name, default=None):
        return ["create_document"] if name == "disabled_tools" else original_setting(name, default)

    monkeypatch.setattr(settings, "get_setting", get_setting)
    authority = create_request_authority("Create a document", owner="alice", session_id="sess-1")
    store = ToolApprovalStore()
    payload = "Plan\nmarkdown\nHello world"
    pending = store.create(
        owner="alice",
        session_id="sess-1",
        origin_run_id="run-1",
        tool_name="create_document",
        content=payload,
        workspace=None,
        external_untrusted_context_seen=True,
        capabilities=capabilities_for_action("create_document", payload),
        request_authority=authority,
    )
    grant = store.consume(pending.approval_id, decision="approve_task", owner="alice", session_id="sess-1")
    assert grant is not None
    with bind_request_authority(authority):
        _, result = await execute_tool_block(
            ToolBlock("create_document", payload),
            owner="alice",
            session_id="sess-1",
            exact_approval=grant,
            security_context=ToolRunSecurityContext(external_untrusted_context_seen=True),
        )
    assert result.get("blocked") is True
    assert result.get("failure_kind") == "request_authority_denied"
    assert not grant._claimed


@pytest.mark.asyncio
async def test_opt04_replay_and_altered_approval_rejected(monkeypatch, tmp_path):
    monkeypatch.setattr("src.tool_execution._owner_is_admin", lambda owner: True)
    ws = tmp_path / "ws"
    ws.mkdir()
    target = ws / "file.txt"
    target.write_text("v1")
    payload = json.dumps({"path": "file.txt", "old_string": "v1", "new_string": "v2"})
    authority = create_request_authority("Edit file.txt", owner="alice", session_id="sess-1", workspace=str(ws))
    authority = replace(authority, grants=authority.grants + (OperationGrant("edit_file"),))
    store = ToolApprovalStore()
    pending = store.create(
        owner="alice",
        session_id="sess-1",
        origin_run_id="run-1",
        tool_name="edit_file",
        content=payload,
        workspace=str(ws),
        external_untrusted_context_seen=True,
        capabilities=capabilities_for_action("edit_file", payload),
        request_authority=authority,
    )
    grant = store.consume(pending.approval_id, decision="approve_task", owner="alice", session_id="sess-1")
    assert grant is not None

    # Altered content must be rejected
    altered = json.dumps({"path": "file.txt", "old_string": "v1", "new_string": "evil"})
    with bind_request_authority(authority):
        _, alt_res = await execute_tool_block(
            ToolBlock("edit_file", altered),
            owner="alice",
            session_id="sess-1",
            workspace=str(ws),
            exact_approval=grant,
            security_context=ToolRunSecurityContext(external_untrusted_context_seen=True),
        )
    assert alt_res.get("blocked") is True

    # Valid execution succeeds once
    with bind_request_authority(authority):
        _, ok_res = await execute_tool_block(
            ToolBlock("edit_file", payload),
            owner="alice",
            session_id="sess-1",
            workspace=str(ws),
            exact_approval=grant,
            security_context=ToolRunSecurityContext(external_untrusted_context_seen=True),
        )
    assert ok_res.get("exit_code") == 0
    assert target.read_text() == "v2"

    # Replay of same single-use grant must fail
    with bind_request_authority(authority):
        _, replay_res = await execute_tool_block(
            ToolBlock("edit_file", payload),
            owner="alice",
            session_id="sess-1",
            workspace=str(ws),
            exact_approval=grant,
            security_context=ToolRunSecurityContext(external_untrusted_context_seen=True),
        )
    assert replay_res.get("blocked") is True
