"""Execution outcomes must reach the model, not just the tool-event UI."""
import json
import os

import pytest

from src.agent_tools.subprocess_tools import BashTool
from backend.agent.compact_responses import preview_tool_result_text


@pytest.mark.skipif(os.name == "nt", reason="POSIX-only: enforcing containment (bubblewrap/process group) needed to run native bash; Windows windows_tree gives wall-clock only")
@pytest.mark.asyncio
async def test_failed_shell_retains_exit_status_and_both_streams_for_followup(tmp_path):
    from tests.process_resource_helpers import launch_authority
    cmd = "printf 'PHASE_ONE_DONE\\n'; printf 'CHECK_FAILED\\n' >&2; exit 7"
    with launch_authority(cmd, tmp_path, session_id="chat"):
        result = await BashTool().execute(cmd, {"session_id": "chat"})
    assert result['exit_code'] == 7
    observed = preview_tool_result_text(result, 'bash', {})
    assert 'PHASE_ONE_DONE' in observed and 'CHECK_FAILED' in observed
    assert json.loads(observed)['exit_code'] == 7


def test_partial_output_does_not_hide_error_or_timeout_evidence():
    result = {'output': 'partial data', 'error': 'Timed out', 'exit_code': 124,
              'stdout': 'first chunk', 'stderr': 'diagnostic'}
    observed = json.loads(preview_tool_result_text(result, 'bash', {}))
    assert observed == result


def test_failure_status_survives_observation_truncation():
    observed = preview_tool_result_text({'output': 'x' * 10000, 'exit_code': 9, 'error': 'Incomplete scan'}, 'grep', {})
    assert observed.startswith('{"exit_code": 9, "error": "Incomplete scan"')
    assert 'truncated' in observed
    assert len(observed) < 8100


def test_successful_plain_output_keeps_existing_compact_representation():
    assert preview_tool_result_text({'output': 'alpha', 'exit_code': 0}, 'read_file', {}) == 'alpha'
