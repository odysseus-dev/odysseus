"""Exercise sealed file tools on native filesystems and with optional features disabled."""
import errno
import json
import os
from pathlib import Path
import stat
import subprocess

import pytest

from src.tool_capabilities import ToolRunSecurityContext
from src.tool_execution import execute_tool_block
from src.tool_types import ToolBlock
from tests.runtime_evidence_helpers import server_authorized_executor


@pytest.fixture(autouse=True)
def single_user(monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "false")


async def run_tool(workspace, tool, **args):
    _, result = await server_authorized_executor(execute_tool_block)(
        ToolBlock(tool, json.dumps(args)), workspace=str(workspace), owner="alice",
        security_context=ToolRunSecurityContext(),
    )
    return result


@pytest.mark.asyncio
async def test_native_file_tools(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    note = workspace / "note.txt"
    nested = workspace / "new" / "note.txt"

    for path, content in ((note, "first\n"), (nested, "nested\n"), (note, "second\n")):
        result = await run_tool(workspace, "write_file", path=str(path), content=content)
        assert result["exit_code"] == 0, result
        assert path.read_text() == content

    result = await run_tool(workspace, "edit_file", path=str(note), old_string="second", new_string="edited")
    assert result["exit_code"] == 0, result
    assert note.read_text() == "edited\n"
    result = await run_tool(workspace, "apply_patch", patch_text=(
        "*** Begin Patch\n*** Update File: note.txt\n@@\n-edited\n+patched\n*** End Patch"))
    assert result["exit_code"] == 0, result
    assert note.read_text() == "patched\n"
    assert nested.read_text() == "nested\n"

    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "note.txt"
    sentinel.write_bytes(b"untouched")
    alias = workspace / "alias"
    if os.name == "nt":
        # A real directory junction needs no Windows symlink privilege.
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", "alias", "..\\outside"],
                       cwd=workspace, check=True)
    else:
        alias.symlink_to(outside, target_is_directory=True)
    assert (alias / sentinel.name).samefile(sentinel)
    result = await run_tool(workspace, "write_file", path=str(alias / sentinel.name), content="changed")
    assert result["exit_code"] == 1, result
    assert sentinel.read_bytes() == b"untouched"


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


def hide_dir_fds(monkeypatch):
    for name in ("O_DIRECTORY", "O_NOFOLLOW", "O_CLOEXEC", "O_TMPFILE", "fchmod"):
        monkeypatch.delattr(os, name, raising=False)
    monkeypatch.setattr(os, "supports_dir_fd", set())


@pytest.fixture(params=["missing", "unsupported", "windows"])
def filesystem(request, monkeypatch):
    if request.param == "windows":
        hide_dir_fds(monkeypatch)
    elif request.param == "missing":
        monkeypatch.delattr(os, "O_TMPFILE", raising=False)
    elif request.param == "unsupported":
        refuse_tmpfile(monkeypatch, getattr(errno, "EOPNOTSUPP", None))


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="Windows lacks POSIX file modes")
@pytest.mark.parametrize("filesystem", ["native", "missing", "unsupported", "windows"], indirect=True)
@pytest.mark.parametrize("mask", [0o022, 0o077], ids=["022", "077"])
async def test_new_file_respects_umask(tmp_path, filesystem, mask):
    target = tmp_path / "note.txt"
    previous = os.umask(mask)
    try:
        result = await run_tool(tmp_path, "write_file", path=str(target), content="note")
    finally:
        os.umask(previous)
    assert result["exit_code"] == 0, result
    assert stat.S_IMODE(target.stat().st_mode) == (0o666 & ~mask)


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


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["pdf_extract", "read_file"])
async def test_bound_document_read_without_dir_fds(tmp_path, monkeypatch, tool):
    from src.agent_tools.web_tools import PdfExtractTool

    hide_dir_fds(monkeypatch)
    target = tmp_path / ("doc.pdf" if tool == "pdf_extract" else "doc.docx")
    target.write_bytes(b"fixture\r\n")

    def pdf(source, query):
        with PdfExtractTool._open_local_pdf(Path(source)) as stream:
            return stream.read().decode()

    def office(source, **options):
        assert Path(source) != target
        return Path(source).read_bytes().decode()

    monkeypatch.setattr(PdfExtractTool, "_positioned_table_evidence", staticmethod(pdf))
    monkeypatch.setattr("src.document_processor.extract_local_document", office)
    result = await run_tool(tmp_path, tool, path=str(target), query="fixture")
    assert result["exit_code"] == 0, result
    assert "fixture\r\n" in result["output"]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["write_file", "edit_file", "apply_patch"])
async def test_substituted_handle_is_refused(tmp_path, monkeypatch, operation):
    hide_dir_fds(monkeypatch)
    target = tmp_path / "note.txt"
    target.write_bytes(b"before\n")
    other = tmp_path / "other.txt"
    other.write_bytes(b"before\n")
    real_open = os.open
    opened = []

    def substitute(path, flags, *args, **kwargs):
        if os.fspath(path) == str(target):
            opened.append(path)
            return real_open(other, flags, *args, **kwargs)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", substitute)
    args = {
        "write_file": dict(path=str(target), content="after"),
        "edit_file": dict(path=str(target), old_string="before", new_string="after"),
        "apply_patch": dict(patch_text="*** Begin Patch\n*** Update File: note.txt\n@@\n-before\n+after\n*** End Patch"),
    }
    result = await run_tool(tmp_path, operation, **args[operation])
    assert opened and result["exit_code"] == 1, result
    assert target.read_bytes() == other.read_bytes() == b"before\n"


@pytest.mark.asyncio
async def test_swapped_parent_with_same_leaf_is_refused(tmp_path, monkeypatch):
    hide_dir_fds(monkeypatch)
    parent = tmp_path / "sub"
    parent.mkdir()
    target = parent / "note.txt"
    target.write_bytes(b"before")
    real_open = os.open
    moved = tmp_path / "moved"

    def swap(path, *args, **kwargs):
        if os.fspath(path) == str(target):
            parent.rename(moved)
            parent.mkdir()
            (moved / target.name).rename(target)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", swap)
    result = await run_tool(tmp_path, "write_file", path=str(target), content="after")
    assert moved.exists() and result["exit_code"] == 1, result
    assert target.read_bytes() == b"before"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["outside", "inside", "leaf", "hardlink"])
async def test_write_refuses_links_without_dir_fds(tmp_path, monkeypatch, kind):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    directory = (workspace if kind == "inside" else tmp_path) / "data"
    directory.mkdir()
    sentinel = directory / "note.txt"
    sentinel.write_bytes(b"before")
    target = workspace / "note.txt"
    try:
        if kind == "hardlink":
            os.link(sentinel, target)
        elif kind == "leaf":
            target.symlink_to(sentinel)
        else:
            alias = workspace / "alias"
            alias.symlink_to(directory, target_is_directory=True)
            target = alias / sentinel.name
    except OSError as error:
        pytest.skip(f"host cannot create test link: {error}")
    hide_dir_fds(monkeypatch)
    result = await run_tool(workspace, "write_file", path=str(target), content="after")
    assert result["exit_code"] == 1, result
    assert sentinel.read_bytes() == b"before"


@pytest.mark.asyncio
async def test_patch_shares_new_directories_and_deletes_without_dir_fds(tmp_path, monkeypatch):
    hide_dir_fds(monkeypatch)
    old = tmp_path / "old.txt"
    old.write_bytes(b"old")
    patch = ("*** Begin Patch\n*** Add File: folder/a.txt\n+one\n"
             "*** Add File: folder/b.txt\n+two\n*** Delete File: old.txt\n*** End Patch")
    result = await run_tool(tmp_path, "apply_patch", patch_text=patch)
    assert result["exit_code"] == 0, result
    assert list(tmp_path.iterdir()) == [tmp_path / "folder"]
    assert {p.name: p.read_text().strip() for p in (tmp_path / "folder").iterdir()} == {
        "a.txt": "one", "b.txt": "two",
    }


@pytest.mark.asyncio
async def test_stage_handle_checked_before_writing_without_dir_fds(tmp_path, monkeypatch):
    hide_dir_fds(monkeypatch)
    real_open = os.open
    other = tmp_path / "other.txt"
    other.write_bytes(b"untouched")
    opened = []

    def substitute(path, flags, *args, **kwargs):
        if flags & os.O_EXCL and Path(path).parent == tmp_path:
            opened.append(path)
            return real_open(other, os.O_WRONLY)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", substitute)
    result = await run_tool(tmp_path, "write_file", path=str(tmp_path / "note.txt"), content="after")
    assert opened and result["exit_code"] == 1, result
    assert other.read_bytes() == b"untouched"
    assert list(tmp_path.iterdir()) == [other]
