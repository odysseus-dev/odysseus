"""Exercise sealed file tools with the host's optional filesystem features disabled."""
import errno
import json
import os
from pathlib import Path

import pytest

from src.tool_capabilities import ToolRunSecurityContext
from src.tool_execution import execute_tool_block
from src.tool_types import ToolBlock
from tests.runtime_evidence_helpers import server_authorized_executor


@pytest.fixture(autouse=True)
def admin(monkeypatch):
    monkeypatch.setattr("src.tool_execution._owner_is_admin", lambda owner: True)


async def run_tool(workspace, tool, **args):
    _, result = await server_authorized_executor(execute_tool_block)(
        ToolBlock(tool, json.dumps(args)), workspace=str(workspace), owner="alice",
        security_context=ToolRunSecurityContext(),
    )
    return result


def refuse_tmpfile(monkeypatch, code):
    if not hasattr(os, "O_TMPFILE"):
        pytest.skip("requires a host that can request O_TMPFILE")
    real_open = os.open

    def open_file(path, flags, *args, **kwargs):
        if flags & os.O_TMPFILE == os.O_TMPFILE:
            raise OSError(code, os.strerror(code))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", open_file)
    monkeypatch.setattr(os, "supports_dir_fd", os.supports_dir_fd | {open_file})


@pytest.fixture(params=["missing", "unsupported"])
def filesystem(request, monkeypatch):
    if request.param == "missing":
        monkeypatch.delattr(os, "O_TMPFILE", raising=False)
    else:
        refuse_tmpfile(monkeypatch, errno.EOPNOTSUPP)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["create", "replace", "edit", "patch"])
async def test_bound_mutations(tmp_path, filesystem, operation):
    target = tmp_path / "sub" / "note.txt"
    if operation != "create":
        target.parent.mkdir()
        target.write_bytes(b"before\n")
    if operation == "patch":
        result = await run_tool(tmp_path, "apply_patch", patch_text=(
            "*** Begin Patch\n*** Update File: sub/note.txt\n@@\n-before\n+after\n*** End Patch"))
    elif operation == "edit":
        result = await run_tool(tmp_path, "edit_file", path=str(target), old_string="before", new_string="after")
    else:
        result = await run_tool(tmp_path, "write_file", path=str(target), content="after\n")
    assert result["exit_code"] == 0, result
    assert target.read_text() == "after\n"
    assert list(target.parent.iterdir()) == [target]


@pytest.mark.asyncio
@pytest.mark.parametrize("concurrent", [False, True])
async def test_named_stage_cleanup_on_failed_publication(tmp_path, monkeypatch, filesystem, concurrent):
    target = tmp_path / "new.txt"
    real_link = os.link
    seen = []

    def link(source, destination, **kwargs):
        if Path(destination).name == target.name:
            seen.append(source)
            assert not target.exists()
            assert (tmp_path / source).read_bytes() == b"complete"
            if not concurrent:
                raise PermissionError("link denied")
            target.write_bytes(b"concurrent")
        return real_link(source, destination, **kwargs)

    monkeypatch.setattr(os, "link", link)
    result = await run_tool(tmp_path, "write_file", path=str(target), content="complete")
    assert seen and result["exit_code"] == 1, result
    assert list(tmp_path.iterdir()) == ([target] if concurrent else [])
    if concurrent:
        assert target.read_bytes() == b"concurrent"


@pytest.mark.asyncio
async def test_tmpfile_permission_failure_is_final(tmp_path, monkeypatch):
    refuse_tmpfile(monkeypatch, errno.EACCES)
    result = await run_tool(tmp_path, "write_file", path=str(tmp_path / "note.txt"), content="after")
    assert result["exit_code"] == 1
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_failed_stage_write_leaves_no_files(tmp_path, monkeypatch, filesystem):
    real_write = os.write

    def write(fd, data):
        if data == b"interrupted":
            raise OSError(errno.ENOSPC, "disk full")
        return real_write(fd, data)

    monkeypatch.setattr(os, "write", write)
    result = await run_tool(tmp_path, "write_file", path=str(tmp_path / "note.txt"), content="interrupted")
    assert result["exit_code"] == 1
    assert not list(tmp_path.iterdir())
