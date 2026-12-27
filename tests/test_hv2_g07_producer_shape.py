"""Gate 07 / G07-C: the negative-result classifier against the REAL native bash producer.

The informative-negative rule reads facts that only ``_run_owned_command``'s
completed-process return carries. This file runs the real producer (the same
fixture and trivially safe shell commands as ``test_native_execution_containment``)
and classifies what it actually returns, so the rule is not validated only
against hand-built dictionaries.
"""
import os

import pytest

from src import containment, tool_execution
from src.agent_evidence import command_is_test
from src.agent_runtime.recovery_policy import ADHOC_HTTP_GUARD_KIND, ResultClass, classify_record
from src.agent_tools import subprocess_tools
from src.tool_capabilities import tool_result_is_successful
from tests.hv2_g07_loop_scenarios import forbid_network

TEST_COMMAND = "python3 -m unittest discover -s tests -v"


@pytest.fixture(autouse=True)
def native_boundary(tmp_path, monkeypatch):
    from src.agent_runtime import process_resources
    from tests.process_resource_helpers import authorized_handler
    attempts = forbid_network(monkeypatch)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(tool_execution, "agent_cwd", lambda: str(workspace))
    monkeypatch.setattr(containment, "_store_path", lambda: tmp_path / "private" / "grants.json")
    monkeypatch.setattr(process_resources, "_LAUNCH_DIR", tmp_path / "private" / "launches")
    for cls in (subprocess_tools.BashTool, subprocess_tools.PythonTool):
        original = cls.execute

        async def execute(self, content, ctx, _original=original):
            return await authorized_handler(_original.__get__(self), workspace)(content, ctx)

        monkeypatch.setattr(cls, "execute", execute)
    monkeypatch.setattr(containment, "CONTAINMENT_MODE", containment.MODE_REPORT_ONLY)
    monkeypatch.setattr(containment, "MECHANISMS", tuple(
        m for m in containment.MECHANISMS if m.name == "process_group"))
    yield workspace
    assert attempts == []


def _classify(result, content=TEST_COMMAND):
    return classify_record("bash", content, result, is_success=tool_result_is_successful,
                           is_test_command=command_is_test)


async def _run(command):
    return await subprocess_tools.BashTool().execute(
        command, {"subproc_env": {"PATH": "/usr/bin:/bin"}})


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell fixture")
@pytest.mark.asyncio
async def test_real_producer_nonzero_exit_of_a_test_run_is_informative():
    result = await _run("printf 'FAILED (failures=1)\\n'; exit 1")
    assert result["exit_code"] == 1 and "error" not in result
    assert result["teardown"]["dead"] is True and result["containment"]["executed"] is True
    assert _classify(result) is ResultClass.INFORMATIVE_NEGATIVE


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell fixture")
@pytest.mark.asyncio
async def test_real_producer_success_stays_success():
    result = await _run("printf 'OK\\n'; exit 0")
    assert _classify(result) is ResultClass.SUCCESS


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell fixture")
@pytest.mark.asyncio
@pytest.mark.parametrize("command", [
    "sudo true",                                  # privilege guard: error, no process
    "curl https://example.test/a",                # ad-hoc HTTP guard: error, no process
])
async def test_real_producer_guards_are_never_informative(command):
    result = await _run(command)
    assert result.get("exit_code") == 1 and "error" in result
    assert _classify(result) is ResultClass.FAILURE


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell fixture")
@pytest.mark.asyncio
async def test_real_producer_command_not_found_is_not_informative():
    result = await _run("definitely_not_a_command_xyz_123")
    assert result["exit_code"] == 127
    assert _classify(result) is ResultClass.FAILURE


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell fixture")
@pytest.mark.asyncio
async def test_real_producer_nonzero_exit_of_a_non_test_command_is_not_informative():
    result = await _run("printf 'No such file\\n'; exit 1")
    assert _classify(result, content="cat missing.txt") is ResultClass.FAILURE


@pytest.mark.asyncio
async def test_typed_guard_result_from_the_real_tool_is_never_informative(monkeypatch):
    from src.agent_runtime.recovery_policy import RecoveryFlags
    from src.agent_runtime.recovery_scope import bind_recovery_flags
    with bind_recovery_flags(RecoveryFlags(guard_advice=True)):
        result = await _run("curl https://example.test/a")
    assert result["failure_kind"] == ADHOC_HTTP_GUARD_KIND
    assert _classify(result) is ResultClass.FAILURE
