"""The end of a long command output reaches the model, the page and later jobs."""
import json
import os
import re
import sys

import pytest

from backend.agent.compact_responses import preview_tool_result_text
from src import bg_jobs, containment
from src.agent_runtime.canonical_results import result_projection
from src.agent_tools import subprocess_tools
from src.tool_execution import format_tool_result
from src.tool_types import ToolBlock
from src.tool_utils import MAX_OUTPUT_CHARS, clip_middle
from tests.test_native_execution_containment import native_boundary  # noqa: F401  (fixture)

NOTE = re.compile(r"\n\.\.\. \[truncated: (\d+) characters left out here\] \.\.\.\n")
LOG = "collected 900 items\n" + "tests/test_x.py PASSED\n" * 3000 + 'E   AssertionError: "blue" != "red"\n1 failed'


def whole_length(text):
    return len(NOTE.sub("", text)) + sum(int(count) for count in NOTE.findall(text))


def test_clip_keeps_both_ends_and_counts_the_rest():
    clipped = clip_middle(LOG, 5000)
    assert len(clipped) <= 5000
    assert clipped.startswith("collected 900 items") and clipped.endswith("1 failed")
    assert whole_length(clipped) == len(LOG)


@pytest.mark.parametrize("second", [9000, 4000, 300])
def test_clipping_again_leaves_one_note_with_the_full_count(second):
    again = clip_middle(clip_middle(LOG, 10_000), second)
    assert len(again) <= second
    assert len(NOTE.findall(again)) == 1
    assert whole_length(again) == len(LOG)


@pytest.mark.parametrize("text, limit, expected", [
    ("short", 100, "short"), ("x" * 100, 100, "x" * 100), (None, 10, ""), (12, 10, "12"),
    ("abcdef", 3, "abc"), ("abcdef", 0, ""),
])
def test_clip_edges(text, limit, expected):
    assert clip_middle(text, limit) == expected


def test_the_exit_code_survives_a_long_output():
    text = format_tool_result("bash: pytest", {"output": LOG[:MAX_OUTPUT_CHARS], "exit_code": 1})
    assert len(text) <= MAX_OUTPUT_CHARS
    assert text.endswith("**exit_code:** 1")


@pytest.mark.parametrize("result", [
    {"output": LOG, "exit_code": 0},
    {"output": LOG, "exit_code": 1, "containment": {"contained": True}},
    {"error": "bash: timed out after 5s", "exit_code": 124, "stdout": LOG, "stderr": LOG},
    {"output": '"\\\n' * 5000 + "1 failed", "exit_code": 1},
], ids=["passed", "failed", "timed out", "costly to encode"])
def test_the_model_sees_the_end(result):
    text = preview_tool_result_text(result, "bash", {})
    assert len(text) <= 8000
    assert "1 failed" in text
    if result["exit_code"]:
        seen = json.loads(text)
        assert seen["exit_code"] == result["exit_code"]
        assert seen.get("error") == result.get("error")


def test_the_page_sees_the_end_of_commands_only():
    shown, _fields = result_projection(ToolBlock("bash", "pytest"), {"output": LOG, "exit_code": 0}, "c1")
    assert len(shown) <= 8000 and shown.endswith("1 failed")
    page, _fields = result_projection(ToolBlock("read_file", "{}"), {"output": LOG, "exit_code": 0}, "c2")
    assert page == LOG[:8000]


def test_a_finished_job_reports_the_end(tmp_path):
    log = tmp_path / "job.log"
    log.write_text(LOG)
    text = bg_jobs._read_output({"log_path": str(log)})
    assert len(text) <= bg_jobs._MAX_OUTPUT_CHARS and text.endswith("1 failed")


@pytest.mark.skipif(os.name == "nt", reason="real POSIX process")
@pytest.mark.parametrize("size, left_out", [(100, 0), (150, 0), (200, 0), (201, 1), (200_000, 199_800)])
async def test_capture_keeps_the_end_within_its_limit(native_boundary, size, left_out):  # noqa: F811
    spec = containment.ContainmentSpec(
        workspace=str(native_boundary), env=dict(os.environ), wall_clock_s=10,
        required=frozenset({containment.PROCESS_TREE, containment.WALL_CLOCK}), max_output_bytes=100)
    written = []
    result = await containment.run(
        containment.acquire(spec, owner="end"),
        [sys.executable, "-c", f"import sys; sys.stdout.write(('0123456789' * {size})[-{size}:])"],
        argv=True, output_cb=written.append)
    text = ("0123456789" * size)[-size:]
    assert result.stdout == "".join(written) == text[:100]
    assert result.output_truncated is (size > 100)
    assert NOTE.sub("", result.stdout_rest) == text[max(100, size - 100):]
    assert sum(int(n) for n in NOTE.findall(result.stdout_rest)) == left_out


@pytest.mark.skipif(os.name == "nt", reason="real POSIX process")
async def test_a_character_split_by_the_limit_is_whole(native_boundary):  # noqa: F811
    spec = containment.ContainmentSpec(
        workspace=str(native_boundary), env=dict(os.environ), wall_clock_s=10,
        required=frozenset({containment.PROCESS_TREE, containment.WALL_CLOCK}), max_output_bytes=100)
    result = await containment.run(
        containment.acquire(spec, owner="split"),
        [sys.executable, "-c", "import sys; sys.stdout.buffer.write('€'.encode() * 60)"], argv=True)
    assert result.stdout + result.stdout_rest == "€" * 60


@pytest.mark.skipif(os.name == "nt", reason="real POSIX process")
async def test_a_failing_command_ends_with_its_reason(native_boundary):  # noqa: F811
    result = await subprocess_tools.BashTool().execute(
        "echo first; seq 1 30000; echo 'the real reason' >&2; exit 7", {"session_id": "long-failure"})
    assert result["exit_code"] == 7 and result["output_truncated"] is True
    assert result["output"].startswith("first\n1\n2\n")
    assert "\n30000\nSTDERR: the real reason" in result["output"]
    assert len(result["output"]) <= MAX_OUTPUT_CHARS
    assert "the real reason" in preview_tool_result_text(result, "bash", {})
