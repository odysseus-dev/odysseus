"""Delegated remote-Windows serve keeps the venv activation path literal (S1 U1-2)."""
import json

import pytest

from src.agent_runtime.authority import OperationGrant, RequestAuthority
from src.tool_approvals import ToolApprovalStore
from src.tool_capabilities import ToolRunSecurityContext, capabilities_for_action
from src.tool_types import ToolBlock
from src import tool_execution
from tests.test_wave3_local_control import CONTROL_ACCOUNT_CREATED, control_app  # noqa: F401


@pytest.mark.asyncio
async def test_delegated_remote_windows_venv_env_prefix(control_app, monkeypatch):
    from routes import cookbook_routes
    from unittest.mock import AsyncMock
    _, spawned, work = control_app
    state = json.loads((work / "cookbook.json").read_text())
    state["env"] = {"servers": [{"host": "winbox", "env": "venv",
                                  "envPath": "C:\\Users\\O'Brien\u2019s\\venv", "platform": "windows"}]}
    (work / "cookbook.json").write_text(json.dumps(state))
    monkeypatch.setattr(cookbook_routes, "_binary_available", AsyncMock(return_value=True))
    copied = []

    async def scp(path, *a, **k):
        copied.append(path.read_text(encoding="utf-8-sig"))
        return 1, b"", b"fixture: intercepted"

    monkeypatch.setattr(cookbook_routes, "run_scp_async", scp)
    content = json.dumps({"repo_id": "org/model", "host": "winbox",
                          "cmd": "llama-server --model 'C:\\Models\\m.gguf'"})
    authority = RequestAuthority("rt-env", "alice", "thread", str(work), (OperationGrant("serve_model"),),
                                 owner_created=CONTROL_ACCOUNT_CREATED)
    store = ToolApprovalStore()
    pending = store.create(owner="alice", session_id="thread", origin_run_id="run",
                           tool_name="serve_model", content=content, workspace=str(work),
                           request_authority=authority, external_untrusted_context_seen=True,
                           capabilities=capabilities_for_action("serve_model", content))
    exact = store.consume(pending.approval_id, decision="approve", owner="alice", session_id="thread")
    _, result = await tool_execution.execute_tool_block(
        ToolBlock("serve_model", content), owner="alice", session_id="thread", workspace=str(work),
        request_authority=authority, exact_approval=exact,
        security_context=ToolRunSecurityContext(external_untrusted_context_seen=True))
    assert copied, result
    lines = copied[0].splitlines()
    env_line = next(l for l in lines if l.startswith("& '") and "Activate" in l)
    assert any(l.startswith("& 'llama-server'") for l in lines)
    assert env_line == "& 'C:\\Users\\O''Brien\u2019\u2019s\\venv\\Scripts\\Activate.ps1'", env_line


@pytest.mark.parametrize("prefix", ["& '~/venv/Scripts/Activate.ps1'", "& '~\\venv\\Scripts\\Activate.ps1'", "& '~'"])
def test_delegated_powershell_prefix_refuses_target_home(prefix):
    from fastapi import HTTPException
    from routes.cookbook_helpers import _safe_env_prefix

    with pytest.raises(HTTPException) as exc:
        _safe_env_prefix(prefix, allow_target_expansion=False)
    assert exc.value.status_code == 400
    # Direct operator launches keep their bounded form.
    assert _safe_env_prefix(prefix) == prefix


def test_powershell_prefix_round_trips_backslashes():
    from routes.cookbook_helpers import _safe_env_prefix

    prefix = "& 'C:\\Users\\me\\venv\\Scripts\\Activate.ps1'"
    assert _safe_env_prefix(prefix, allow_target_expansion=False) == prefix
