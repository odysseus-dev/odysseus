"""OPT-06 capability regressions: grep fallback worker, todowrite, apply_patch sealing, create_document validation."""
from __future__ import annotations

from dataclasses import replace
import json
import shutil

import pytest

from src.agent_runtime.authority import (
    OperationGrant,
    bind_request_authority,
    create_request_authority,
)
from src.agent_tools.document_tools import CreateDocumentTool
from src.agent_tools.filesystem_tools import GrepTool
from src.tool_approvals import ToolApprovalStore
from src.tool_capabilities import ToolRunSecurityContext, capabilities_for_action
from src.tool_execution import execute_tool_block
from src.tool_types import ToolBlock


@pytest.mark.asyncio
async def test_opt06_grep_fallback_worker_without_rg(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "notes.py").write_text("target_symbol = 42\n")
    (ws / ".env").write_text("target_symbol=secret\n")

    monkeypatch.setattr(shutil, "which", lambda _cmd: None)
    res = await GrepTool().execute(
        json.dumps({"pattern": "target_symbol", "path": str(ws)}),
        {"workspace": str(ws)},
    )
    assert res.get("exit_code") == 0
    assert "notes.py:1:target_symbol = 42" in res.get("output", "")
    assert ".env" not in res.get("output", "")


@pytest.mark.asyncio
async def test_opt06_todowrite_dispatch_succeeds(monkeypatch):
    monkeypatch.setattr("src.tool_execution._owner_is_admin", lambda owner: True)
    authority = create_request_authority("Track coding tasks", owner="alice", session_id="sess-1")
    authority = replace(authority, grants=authority.grants + (OperationGrant("todowrite"),))
    payload = json.dumps({
        "todos": [
            {"id": "1", "content": "Inspect code", "status": "completed", "priority": "high"},
            {"id": "2", "content": "Run tests", "status": "in_progress", "priority": "medium"},
        ]
    })
    with bind_request_authority(authority):
        _, result = await execute_tool_block(
            ToolBlock("todowrite", payload),
            owner="alice",
            session_id="sess-1",
            security_context=ToolRunSecurityContext(),
        )
    assert result.get("exit_code") == 0


@pytest.mark.asyncio
async def test_opt06_apply_patch_exact_approval_seals_resource_identity(monkeypatch, tmp_path):
    monkeypatch.setattr("src.tool_execution._owner_is_admin", lambda owner: True)
    ws = tmp_path / "ws"
    ws.mkdir()
    target = ws / "app.txt"
    target.write_text("alpha\nbeta\n")
    patch_text = "*** Begin Patch\n*** Update File: app.txt\n@@\n alpha\n-beta\n+gamma\n*** End Patch"
    payload = json.dumps({"patch_text": patch_text})
    authority = create_request_authority("Patch app.txt", owner="alice", session_id="sess-1", workspace=str(ws))
    authority = replace(authority, grants=authority.grants + (OperationGrant("apply_patch"),))
    store = ToolApprovalStore()
    pending = store.create(
        owner="alice",
        session_id="sess-1",
        origin_run_id="run-1",
        tool_name="apply_patch",
        content=payload,
        workspace=str(ws),
        external_untrusted_context_seen=True,
        capabilities=capabilities_for_action("apply_patch", payload),
        request_authority=authority,
    )
    assert pending.resource_operation is not None
    grant = store.consume(pending.approval_id, decision="approve_task", owner="alice", session_id="sess-1")
    assert grant is not None
    with bind_request_authority(authority):
        _, result = await execute_tool_block(
            ToolBlock("apply_patch", payload),
            owner="alice",
            session_id="sess-1",
            workspace=str(ws),
            exact_approval=grant,
            security_context=ToolRunSecurityContext(external_untrusted_context_seen=True),
        )
    assert result.get("exit_code") == 0
    assert target.read_text() == "alpha\ngamma\n"


@pytest.mark.asyncio
async def test_opt06_create_document_rejects_empty_input():
    res = await CreateDocumentTool().execute("", {"session_id": "sess-1", "owner": "alice"})
    assert res.get("exit_code") == 1
    assert "error" in res
