"""Late-bound serve paths must not be executable using exact tool approvals."""
import json

import pytest

from src.agent_runtime.authority import OperationGrant, RequestAuthority
from src.tool_approvals import ToolApprovalStore
from src.tool_capabilities import ToolRunSecurityContext, capabilities_for_action
from src.tool_types import ToolBlock
from src import tool_execution
from tests.test_wave3_local_control import CONTROL_ACCOUNT_CREATED, control_app


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["local", "remote", "windows"])
@pytest.mark.parametrize("arg", ["$HOME/models/m.gguf", '"${MODEL_FILE}"', "~/models/m.gguf",
                                 '"$(printf %s \'/models/m.gguf\')"'])
async def test_exact_approval_cannot_launch_late_bound_model_path(control_app, monkeypatch, target, arg):
    _, spawned, work = control_app
    from routes import cookbook_routes
    from unittest.mock import AsyncMock
    monkeypatch.setattr(cookbook_routes, "_binary_available", AsyncMock(return_value=True))
    copy = AsyncMock(return_value=(1, b"", b"fixture: intercepted"))
    monkeypatch.setattr(cookbook_routes, "run_scp_async", copy)
    async def env_config(host):
        return {"platform": "windows" if target == "windows" else "linux"}
    monkeypatch.setattr("src.tools.cookbook._cookbook_env_for_host", env_config)
    content = json.dumps({
        "repo_id": "org/model", "cmd": f"llama-server --model {arg}",
        **({"local": True} if target == "local" else {"host": "gpu.example"}),
    })
    authority = RequestAuthority("approval-request", "alice", "thread", str(work),
                                 (OperationGrant("serve_model"),), owner_created=CONTROL_ACCOUNT_CREATED)
    store = ToolApprovalStore()
    monkeypatch.setenv("HOME", "/approved/home")
    monkeypatch.setenv("MODEL_FILE", "/approved/model.gguf")
    pending = store.create(owner=authority.owner, session_id=authority.session_id,
                           origin_run_id="run", tool_name="serve_model", content=content,
                           workspace=authority.workspace, request_authority=authority,
                           external_untrusted_context_seen=True,
                           capabilities=capabilities_for_action("serve_model", content))
    exact = store.consume(pending.approval_id, decision="approve",
                          owner=authority.owner, session_id=authority.session_id)
    monkeypatch.setenv("HOME", "/changed/home")
    monkeypatch.setenv("MODEL_FILE", "/changed/model.gguf")
    _, result = await tool_execution.execute_tool_block(
        ToolBlock("serve_model", content), owner=authority.owner, session_id=authority.session_id,
        workspace=authority.workspace, request_authority=authority, exact_approval=exact,
        security_context=ToolRunSecurityContext(external_untrusted_context_seen=True))
    assert result["exit_code"] == 1, result
    assert "explicit literal" in result["error"], result
    assert not spawned
    copy.assert_not_awaited()


@pytest.mark.parametrize("arg", ["$HOME/m", '"${MODEL_FILE}"', "~/m", '"$(printf %s \'/m\')"'])
def test_exact_render_refuses_late_bound_arguments(arg):
    from routes.cookbook_helpers import _validate_serve_cmd
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        _validate_serve_cmd(f"llama-server --model {arg}", allow_target_expansion=False)
    assert "explicit literal" in exc.value.detail


def test_literal_argument_is_stable_across_target_environment_changes():
    from routes.cookbook_helpers import _validate_serve_cmd, _powershell_serve_statement
    from tests.helpers.shell_argv import bash_argv
    cmd = "llama-server --model '/approved model/m.gguf' --alias '${MODEL_FILE}'"
    rendered = _validate_serve_cmd(cmd, allow_target_expansion=False)
    assert bash_argv(rendered, home="/approved", model_file="/approved/m") == bash_argv(
        rendered, home="/changed", model_file="/changed/m")
    assert _powershell_serve_statement(rendered) == (
        "& 'llama-server' '--model' '/approved model/m.gguf' '--alias' '${MODEL_FILE}'"
    )

@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["local", "remote", "windows"])
async def test_literal_exact_approval_reaches_runner_without_variable_resolution(control_app, monkeypatch, target):
    from routes import cookbook_routes
    from unittest.mock import AsyncMock
    from tests.helpers.shell_argv import bash_argv
    _, spawned, work = control_app
    monkeypatch.setattr(cookbook_routes, "_binary_available", AsyncMock(return_value=True))
    monkeypatch.setattr(cookbook_routes, "_auto_register_llm_endpoint", lambda *a, **k: None)
    copied = []

    async def scp(path, *args, **kwargs):
        copied.append(path.read_text(encoding="utf-8-sig"))
        return 1, b"", b"fixture: intercepted"

    async def env_config(host):
        return {"platform": "windows" if target == "windows" else "linux"}

    monkeypatch.setattr(cookbook_routes, "run_scp_async", scp)
    monkeypatch.setattr("src.tools.cookbook._cookbook_env_for_host", env_config)
    cmd = "llama-server --model '/approved model/m.gguf' --alias '${MODEL_FILE}'"
    content = json.dumps({
        "repo_id": "org/model", "cmd": cmd,
        **({"local": True} if target == "local" else {"host": "gpu.example"}),
    })
    authority = RequestAuthority("approval-literal", "alice", "thread", str(work),
                                 (OperationGrant("serve_model"),), owner_created=CONTROL_ACCOUNT_CREATED)
    store = ToolApprovalStore()
    monkeypatch.setenv("MODEL_FILE", "/approved/m")
    pending = store.create(owner=authority.owner, session_id=authority.session_id,
                           origin_run_id="run", tool_name="serve_model", content=content,
                           workspace=authority.workspace, request_authority=authority,
                           external_untrusted_context_seen=True,
                           capabilities=capabilities_for_action("serve_model", content))
    exact = store.consume(pending.approval_id, decision="approve",
                          owner=authority.owner, session_id=authority.session_id)
    monkeypatch.setenv("MODEL_FILE", "/changed/m")
    kwargs = dict(owner=authority.owner, session_id=authority.session_id,
                  workspace=authority.workspace, request_authority=authority, exact_approval=exact,
                  security_context=ToolRunSecurityContext(external_untrusted_context_seen=True))
    _, result = await tool_execution.execute_tool_block(ToolBlock("serve_model", content), **kwargs)
    if target == "local":
        assert result["exit_code"] == 0, result
        assert len(spawned) == 1
        runner = next((work / "tmux").glob("*_run.sh")).read_text()
    else:
        assert result["error"] == "fixture: intercepted", result
        assert len(copied) == 1
        runner = copied[0]
    if target == "windows":
        assert "& 'llama-server' '--model' '/approved model/m.gguf' '--alias' '${MODEL_FILE}'" in runner.splitlines()
    else:
        line = next(line for line in runner.splitlines() if line.startswith("llama-server --model "))
        assert bash_argv(line, model_file="/changed/m") == (
            "<llama-server><--model></approved model/m.gguf><--alias><${MODEL_FILE}>\n[exit 0]"
        )
    _, replay = await tool_execution.execute_tool_block(ToolBlock("serve_model", content), **kwargs)
    assert replay["exit_code"] == 1
    assert len(spawned) + len(copied) == 1


@pytest.mark.asyncio
async def test_saved_preset_and_scheduled_launch_cannot_defer_model_path(control_app, monkeypatch):
    from src import builtin_actions
    from src.agent_runtime.authority import bind_request_authority, seal_task_authority, restore_task_authority
    from routes import cookbook_routes
    from unittest.mock import AsyncMock
    _, spawned, work = control_app
    monkeypatch.setattr(cookbook_routes, "_binary_available", AsyncMock(return_value=True))
    cmd = "llama-server --model ${HOME}/m.gguf"
    (work / "cookbook.json").write_text(json.dumps({
        "presets": [{"name": "preset", "model": "org/model", "cmd": cmd}]
    }))
    authority = RequestAuthority("preset-request", "alice", "thread", str(work),
                                 (OperationGrant("serve_preset"),), owner_created=CONTROL_ACCOUNT_CREATED)
    _, result = await tool_execution.execute_tool_block(
        ToolBlock("serve_preset", '{"name":"preset"}'), owner="alice", session_id="thread",
        workspace=str(work), request_authority=authority, security_context=ToolRunSecurityContext())
    assert result["exit_code"] == 1, result
    assert "explicit literal" in result["error"], result
    command = json.dumps({"repo_id": "org/model", "cmd": cmd, "set_default": False})
    snapshot = seal_task_authority(command, "action", "cookbook_serve", owner="alice")
    scheduled = restore_task_authority(snapshot, command, "action", "cookbook_serve", owner="alice")
    with bind_request_authority(scheduled):
        message, ok = await builtin_actions.action_cookbook_serve("alice", command=command)
    assert not ok and "explicit literal" in message, message
    assert not spawned


def test_exact_rejects_late_bound_activation_and_gguf_discovery():
    from routes.cookbook_helpers import _safe_env_prefix, _validate_serve_cmd
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        _safe_env_prefix("source ~/venv/bin/activate", allow_target_expansion=False)
    assert "explicit literal" in exc.value.detail
    cmd = (
        "MODEL_FILE=$(printf %s '/models/m.gguf') "
        '&& { [ -n "$MODEL_FILE" ] && [ -f "$MODEL_FILE" ]; } '
        '|| { echo "ERROR: missing"; exit 1; } '
        '&& llama-server --model "$MODEL_FILE"'
    )
    with pytest.raises(HTTPException) as exc:
        _validate_serve_cmd(cmd, allow_target_expansion=False)
    assert "explicit literal" in exc.value.detail
    assert _validate_serve_cmd(cmd)


def test_tilde_assignment_quote_intent_is_preserved():
    from routes.cookbook_helpers import _validate_serve_cmd, _powershell_serve_statement
    from fastapi import HTTPException
    with pytest.raises(HTTPException):
        _validate_serve_cmd("CACHE=~/cache llama-server --model /models/m", allow_target_expansion=False)
    cmd = _validate_serve_cmd("CACHE='~/cache' llama-server --model /models/m", allow_target_expansion=False)
    assert _powershell_serve_statement(cmd) == "$env:CACHE = '~/cache'; & 'llama-server' '--model' '/models/m'"
