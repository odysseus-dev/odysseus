"""Deterministic filesystem identity substitution with synthetic local files."""
from contextlib import contextmanager
from dataclasses import replace
import json
import os
from pathlib import Path
import sys

import pytest

from src.agent_runtime.authority import OperationGrant, create_request_authority
from src.agent_runtime.resource_binding import BoundFilesystemOperation
from src.tool_approvals import ToolApprovalStore
from src.tool_capabilities import ToolRunSecurityContext, capabilities_for_action
from src.tool_execution import execute_tool_block
from src.tool_types import ToolBlock
from tests.runtime_evidence_helpers import server_authorized_executor


pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux descriptor publication qualification")


@pytest.mark.asyncio
@pytest.mark.parametrize("timing", ["before_open", "after_open"])
@pytest.mark.parametrize("tool", ["edit_file", "read_file"])
async def test_bound_handler_uses_only_the_sealed_inode(tmp_path, monkeypatch, timing, tool):
    monkeypatch.setattr("src.tool_execution._owner_is_admin", lambda owner: True)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / ("sealed.docx" if tool == "read_file" else "sealed.txt")
    target.write_bytes(b"authorized\r\nsource\r\n")
    moved = workspace / "previous"
    outside = tmp_path / "isolated"
    outside.write_bytes(b"outside sentinel")
    original_open = BoundFilesystemOperation.open_file

    def change_path():
        target.rename(moved)
        target.symlink_to(outside)

    @contextmanager
    def instrumented_open(self, path, **options):
        assert path == str(target)
        if timing == "before_open":
            change_path()
        with original_open(self, path, **options) as fd:
            if timing == "after_open":
                change_path()
            yield fd

    def extract(path, *, display_name, analyze_embedded_images):
        assert path != str(target) and Path(path).name == target.name
        assert display_name == target.name and not analyze_embedded_images
        return Path(path).read_bytes().decode()

    monkeypatch.setattr(BoundFilesystemOperation, "open_file", instrumented_open)
    monkeypatch.setattr("src.document_processor.extract_local_document", extract)
    content = json.dumps({"path": str(target), "old_string": "authorized", "new_string": "edited"}) if tool == "edit_file" else str(target)
    _, result = await server_authorized_executor(execute_tool_block)(
        ToolBlock(tool, content), workspace=str(workspace), owner="alice",
        security_context=ToolRunSecurityContext(),
    )
    assert outside.read_bytes() == b"outside sentinel"
    assert target.is_symlink()
    if timing == "before_open":
        assert result["exit_code"] == 1
        assert moved.read_bytes() == b"authorized\r\nsource\r\n"
    elif tool == "edit_file":
        assert result["exit_code"] == 0, result
        assert moved.read_bytes() == b"edited\r\nsource\r\n"
    else:
        assert result["exit_code"] == 0, result
        assert moved.read_bytes() == b"authorized\r\nsource\r\n"
        assert result["output"] == "authorized\r\nsource\r\n"


@pytest.mark.asyncio
async def test_approval_continuation_does_not_reopen_edit_target(tmp_path, monkeypatch):
    monkeypatch.setattr("src.tool_execution._owner_is_admin", lambda owner: True)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "sealed.txt"
    target.write_text("before")
    outside = tmp_path / "isolated"
    outside.write_text("outside sentinel")
    moved = workspace / "previous"
    owner, session = "alice", "fixture"
    authority = create_request_authority(
        "Edit sealed.txt", owner=owner, session_id=session, workspace=str(workspace),
    )
    authority = replace(authority, grants=(OperationGrant("edit_file"),))
    payload = json.dumps({"path": str(target), "old_string": "before", "new_string": "after"})
    store = ToolApprovalStore()
    pending = store.create(
        owner=owner, session_id=session, origin_run_id="fixture-run",
        tool_name="edit_file", content=payload, workspace=str(workspace),
        request_authority=authority, external_untrusted_context_seen=True,
        capabilities=capabilities_for_action("edit_file", payload),
    )
    approval = store.consume(pending.approval_id, decision="approve_task", owner=owner, session_id=session)
    assert approval is not None
    original_open = BoundFilesystemOperation.open_file

    @contextmanager
    def opened(self, path, **options):
        with original_open(self, path, **options) as fd:
            target.rename(moved)
            target.symlink_to(outside)
            yield fd

    monkeypatch.setattr(BoundFilesystemOperation, "open_file", opened)
    _, result = await execute_tool_block(
        ToolBlock("edit_file", payload), owner=owner, session_id=session,
        workspace=str(workspace), request_authority=authority, exact_approval=approval,
        security_context=ToolRunSecurityContext(external_untrusted_context_seen=True),
    )
    assert result["exit_code"] == 0, result
    assert moved.read_text() == "after"
    assert outside.read_text() == "outside sentinel"


@pytest.mark.asyncio
async def test_edit_cancellation_waits_for_descriptor_release():
    import asyncio
    import threading
    from src.agent_tools.filesystem_tools import _run_file_mutation

    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    closed = threading.Event()

    def operation():
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        closed.set()

    task = asyncio.create_task(_run_file_mutation(operation))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert closed.is_set()


@pytest.mark.asyncio
async def test_bound_text_read_checks_the_open_inode(tmp_path, monkeypatch):
    monkeypatch.setattr("src.tool_execution._owner_is_admin", lambda owner: True)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "sealed.txt"
    target.write_text("authorized source")
    held = workspace / "held.txt"
    replacement = workspace / "replacement.txt"
    replacement.write_text("substituted source")
    real_open = os.open

    def open_from_transient_name(path, flags, *args, **kwargs):
        if os.fspath(path) != str(target):
            return real_open(path, flags, *args, **kwargs)
        target.rename(held)
        replacement.rename(target)
        fd = real_open(path, flags, *args, **kwargs)
        target.rename(replacement)
        held.rename(target)
        return fd

    monkeypatch.setattr(os, "open", open_from_transient_name)
    _, result = await server_authorized_executor(execute_tool_block)(
        ToolBlock("read_file", str(target)), workspace=str(workspace), owner="alice",
        security_context=ToolRunSecurityContext(),
    )
    assert result["exit_code"] == 1
    assert "sealed read source" in result["error"]
    assert "substituted source" not in str(result)
    assert target.read_text() == "authorized source"


@pytest.mark.asyncio
@pytest.mark.parametrize("continued", [False, True])
async def test_existing_write_stays_on_the_opened_destination(tmp_path, monkeypatch, continued):
    monkeypatch.setattr("src.tool_execution._owner_is_admin", lambda owner: True)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "sealed.txt"
    target.write_text("before")
    moved = workspace / "previous"
    outside = tmp_path / "isolated"
    outside.write_text("outside sentinel")
    owner, session = "alice", "fixture-session"
    authority = create_request_authority(
        "Write sealed.txt", owner=owner, session_id=session, workspace=str(workspace),
    )
    authority = replace(authority, grants=(OperationGrant("write_file"),))
    payload = json.dumps({"path": str(target), "content": "after"})
    approval = None
    if continued:
        store = ToolApprovalStore()
        pending = store.create(
            owner=owner, session_id=session, origin_run_id="fixture-run",
            tool_name="write_file", content=payload, workspace=str(workspace),
            request_authority=authority, external_untrusted_context_seen=True,
            capabilities=capabilities_for_action("write_file", payload),
        )
        approval = store.consume(pending.approval_id, decision="approve_task", owner=owner, session_id=session)
        assert approval is not None

    original_open = BoundFilesystemOperation.open_file

    @contextmanager
    def opened(self, path, **options):
        with original_open(self, path, **options) as fd:
            target.rename(moved)
            target.symlink_to(outside)
            yield fd

    monkeypatch.setattr(BoundFilesystemOperation, "open_file", opened)
    _, result = await execute_tool_block(
        ToolBlock("write_file", payload), owner=owner, session_id=session,
        workspace=str(workspace), request_authority=authority, exact_approval=approval,
        security_context=ToolRunSecurityContext(external_untrusted_context_seen=continued),
    )
    assert result["exit_code"] == 0, result
    assert moved.read_text() == "after"
    assert outside.read_text() == "outside sentinel"


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [False, True])
async def test_implicit_whitespace_is_published_without_visible_placeholder(tmp_path, monkeypatch, changed):
    monkeypatch.setattr("src.tool_execution._owner_is_admin", lambda owner: True)
    context = ToolRunSecurityContext()
    target = tmp_path / "subdir" / "new.txt"
    real_link = os.link
    seen = []

    def observe_publication(source, destination, *args, **kwargs):
        if destination == target.name and kwargs.get("dst_dir_fd") is not None:
            seen.append(True)
            assert not target.exists()
            if changed:
                target.write_text("concurrent sentinel")
        return real_link(source, destination, *args, **kwargs)

    monkeypatch.setattr(os, "link", observe_publication)
    _, result = await server_authorized_executor(execute_tool_block)(
        ToolBlock("write_file", f"{target}\n \t\n"), workspace=str(tmp_path), owner="alice",
        security_context=context,
    )
    assert seen == [True]
    assert result["exit_code"] == int(changed), result
    assert target.read_text() == ("concurrent sentinel" if changed else " \t\n")


@pytest.mark.asyncio
async def test_existing_write_only_destination_does_not_require_read(tmp_path, monkeypatch):
    monkeypatch.setattr("src.tool_execution._owner_is_admin", lambda owner: True)
    target = tmp_path / "write-only.txt"
    target.write_text("before")
    real_open = BoundFilesystemOperation.open_file
    modes = []

    @contextmanager
    def open_as_owner(self, path, **options):
        modes.append(options.get("write_only", False))
        if not modes[-1]:
            raise PermissionError("fixture cannot read target")
        with real_open(self, path, **options) as fd:
            yield fd

    monkeypatch.setattr(BoundFilesystemOperation, "open_file", open_as_owner)
    payload = json.dumps({"path": str(target), "content": "after"})
    _, result = await server_authorized_executor(execute_tool_block)(
        ToolBlock("write_file", payload), workspace=str(tmp_path), owner="alice",
        security_context=ToolRunSecurityContext(),
    )
    assert modes == [False, True]
    assert "diff" not in result
    assert result["exit_code"] == 0, result
    assert target.read_text() == "after"


@pytest.mark.asyncio
@pytest.mark.parametrize("named", [False, True])
async def test_publication_reports_partial_effect_if_target_parent_moves(tmp_path, monkeypatch, named):
    if named:
        monkeypatch.delattr(os, "O_TMPFILE", raising=False)
    monkeypatch.setattr("src.tool_execution._owner_is_admin", lambda owner: True)
    workspace = tmp_path / "workspace"
    parent = workspace / "destination"
    parent.mkdir(parents=True)
    target = parent / "new.txt"
    moved = workspace / "moved"
    outside = tmp_path / "isolated"
    outside.mkdir()
    sentinel = outside / target.name
    sentinel.write_text("outside sentinel")
    real_link = os.link

    def observe_publication(source, destination, *args, **kwargs):
        if destination == target.name and kwargs.get("dst_dir_fd") is not None:
            parent.rename(moved)
            parent.symlink_to(outside, target_is_directory=True)
        return real_link(source, destination, *args, **kwargs)

    monkeypatch.setattr(os, "link", observe_publication)
    payload = json.dumps({"path": str(target), "content": "staged content"})
    _, result = await server_authorized_executor(execute_tool_block)(
        ToolBlock("write_file", payload), workspace=str(workspace), owner="alice",
        security_context=ToolRunSecurityContext(),
    )
    assert result["exit_code"] == 1
    assert result["mutation_attempted"] is True
    assert list(moved.iterdir()) == [moved / target.name]
    assert (moved / target.name).read_text() == "staged content"
    assert sentinel.read_text() == "outside sentinel"


@pytest.mark.asyncio
async def test_bound_write_does_not_fall_back_without_atomic_publication(tmp_path, monkeypatch):
    monkeypatch.setattr("src.tool_execution._owner_is_admin", lambda owner: True)
    monkeypatch.setattr("src.agent_runtime.resource_binding._DIRFD_LINK_SUPPORTED", False)
    target = tmp_path / "new.txt"
    payload = json.dumps({"path": str(target), "content": "fixture"})
    _, result = await server_authorized_executor(execute_tool_block)(
        ToolBlock("write_file", payload), workspace=str(tmp_path), owner="alice",
        security_context=ToolRunSecurityContext(),
    )
    assert result["exit_code"] == 1
    assert "atomic publication is unavailable" in result["error"]
    assert not target.exists()
