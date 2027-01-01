import asyncio
import io
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile
import pytest

from src.agent_tools.filesystem_tools import ReadFileTool
from src.constants import MAX_READ_CHARS
from src.tool_execution import _active_workspace


@pytest.fixture
def workspace_env(tmp_path):
    ws = tmp_path / "workspace"
    ws.mkdir()
    token = _active_workspace.set(str(ws))
    try:
        yield ws
    finally:
        _active_workspace.reset(token)


# 1. Valid workspace file inspection
@pytest.mark.asyncio
async def test_read_file_valid_text_full_and_backcompat(workspace_env):
    target = workspace_env / "sample.py"
    target.write_text("def hello():\n    return 'world'\n", encoding="utf-8")

    tool = ReadFileTool()

    # JSON input
    res_json = await tool.execute(json.dumps({"path": "/workspace/sample.py"}), {})
    assert res_json["exit_code"] == 0
    assert res_json["output"] == "def hello():\n    return 'world'\n"

    # Relative path in JSON
    res_rel = await tool.execute(json.dumps({"path": "sample.py"}), {})
    assert res_rel["exit_code"] == 0
    assert res_rel["output"] == "def hello():\n    return 'world'\n"

    # Plain text backcompat input
    res_plain = await tool.execute("/workspace/sample.py", {})
    assert res_plain["exit_code"] == 0
    assert res_plain["output"] == "def hello():\n    return 'world'\n"


@pytest.mark.asyncio
async def test_read_file_line_ranges(workspace_env):
    target = workspace_env / "lines.txt"
    lines = [f"line_{i}" for i in range(1, 11)]
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")

    tool = ReadFileTool()

    # Offset 3, limit 2 -> line_3, line_4
    res = await tool.execute(json.dumps({"path": "lines.txt", "offset": 3, "limit": 2}), {})
    assert res["exit_code"] == 0
    assert res["output"] == "line_3\nline_4\n"

    # Offset 8, limit 0 -> line_8 to EOF
    res_tail = await tool.execute(json.dumps({"path": "lines.txt", "offset": 8, "limit": 0}), {})
    assert res_tail["exit_code"] == 0
    assert res_tail["output"] == "line_8\nline_9\nline_10\n"

    # Offset 0, limit 2 -> first 2 lines
    res_head = await tool.execute(json.dumps({"path": "lines.txt", "offset": 0, "limit": 2}), {})
    assert res_head["exit_code"] == 0
    assert res_head["output"] == "line_1\nline_2\n"

    # Offset beyond EOF -> empty output
    res_eof = await tool.execute(json.dumps({"path": "lines.txt", "offset": 50, "limit": 5}), {})
    assert res_eof["exit_code"] == 0
    assert res_eof["output"] == ""


@pytest.mark.asyncio
async def test_read_file_empty_file(workspace_env):
    target = workspace_env / "empty.txt"
    target.write_text("", encoding="utf-8")

    tool = ReadFileTool()
    res = await tool.execute(json.dumps({"path": "empty.txt"}), {})
    assert res == {"output": "", "exit_code": 0}


@pytest.mark.asyncio
async def test_read_file_utf8_multilingual(workspace_env):
    content = "Hello 世界! ¡Hola! Привет мир! 🚀\nLine 2.\n"
    target = workspace_env / "multilingual.txt"
    target.write_text(content, encoding="utf-8")

    tool = ReadFileTool()
    res = await tool.execute(json.dumps({"path": "multilingual.txt"}), {})
    assert res["exit_code"] == 0
    assert res["output"] == content


# 2. Missing or inaccessible paths & error display masking
@pytest.mark.asyncio
async def test_read_file_missing_path(workspace_env):
    tool = ReadFileTool()
    res = await tool.execute(json.dumps({"path": "/workspace/does_not_exist.txt"}), {})
    assert res["exit_code"] == 1
    assert res["error"] == "read_file: /workspace/does_not_exist.txt: not found"
    assert str(workspace_env) not in res["error"]


@pytest.mark.asyncio
async def test_read_file_directory_path(workspace_env):
    subdir = workspace_env / "subdir"
    subdir.mkdir()

    tool = ReadFileTool()
    res = await tool.execute(json.dumps({"path": "/workspace/subdir"}), {})
    assert res["exit_code"] == 1
    assert "is a directory (use ls)" in res["error"]
    assert "/workspace/subdir" in res["error"]
    assert str(workspace_env) not in res["error"]


@pytest.mark.asyncio
async def test_read_file_permission_denied(workspace_env):
    target = workspace_env / "unreadable.txt"
    target.write_text("secret", encoding="utf-8")
    target.chmod(0o000)

    try:
        tool = ReadFileTool()
        res = await tool.execute(json.dumps({"path": "/workspace/unreadable.txt"}), {})
        if os.getuid() != 0:  # Skip if root where chmod 000 is still readable
            assert res["exit_code"] == 1
            assert "permission denied" in res["error"]
            assert "/workspace/unreadable.txt" in res["error"]
            assert str(workspace_env) not in res["error"]
    finally:
        target.chmod(0o644)


# 3. Path traversal attempts
@pytest.mark.asyncio
async def test_read_file_path_traversal_rejected(workspace_env):
    tool = ReadFileTool()

    # Relative dot-dot escape
    res = await tool.execute(json.dumps({"path": "../../etc/passwd"}), {})
    assert res["exit_code"] == 1
    assert "outside the workspace" in res["error"]

    # Absolute path escape
    res_abs = await tool.execute(json.dumps({"path": "/etc/passwd"}), {})
    assert res_abs["exit_code"] == 1
    assert "outside the workspace" in res_abs["error"]


# 4. Symbolic links escaping the authorized workspace
@pytest.mark.asyncio
async def test_read_file_symlink_escaping_workspace_rejected(workspace_env, tmp_path):
    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("outside confidential data", encoding="utf-8")

    link = workspace_env / "escape_link.txt"
    link.symlink_to(outside_file)

    tool = ReadFileTool()
    res = await tool.execute(json.dumps({"path": "/workspace/escape_link.txt"}), {})
    assert res["exit_code"] == 1
    assert "outside the workspace" in res["error"]


@pytest.mark.asyncio
async def test_read_file_legitimate_internal_symlink_allowed(workspace_env):
    real_file = workspace_env / "target.txt"
    real_file.write_text("legitimate internal data", encoding="utf-8")

    link = workspace_env / "internal_link.txt"
    link.symlink_to(real_file)

    tool = ReadFileTool()
    res = await tool.execute(json.dumps({"path": "/workspace/internal_link.txt"}), {})
    assert res["exit_code"] == 0
    assert res["output"] == "legitimate internal data"


@pytest.mark.asyncio
async def test_read_file_symlink_to_sensitive_path_rejected(workspace_env):
    # .ssh directory inside workspace
    ssh_dir = workspace_env / ".ssh"
    ssh_dir.mkdir()
    key_file = ssh_dir / "id_rsa"
    key_file.write_text("ssh-rsa fake", encoding="utf-8")

    link = workspace_env / "key_link.txt"
    link.symlink_to(key_file)

    tool = ReadFileTool()
    res = await tool.execute(json.dumps({"path": "/workspace/key_link.txt"}), {})
    assert res["exit_code"] == 1
    assert "sensitive" in res["error"]


# 5. Owner/project isolation at resource binding boundary
@pytest.mark.asyncio
async def test_read_file_resource_binding_isolation(workspace_env):
    from src.agent_runtime.authority import ExactOperation
    from src.agent_runtime.resource_binding import (
        bind_resource_operation,
        resolve_filesystem_operation,
    )
    from src.agent_runtime.resources import FilesystemRoot, FilesystemScope

    allowed_file = workspace_env / "project_a.txt"
    allowed_file.write_text("project A contents", encoding="utf-8")

    other_file = workspace_env / "project_b.txt"
    other_file.write_text("project B contents", encoding="utf-8")

    root = FilesystemRoot.seal(str(workspace_env), scope=FilesystemScope.WORKSPACE, owner="alice")
    op = ExactOperation.normalize("read_file", json.dumps({"path": "/workspace/project_a.txt"}))
    bound = resolve_filesystem_operation(op, roots=(root,), workspace=str(workspace_env), request_id="req-1")

    tool = ReadFileTool()

    # Within bound scope: project_a is permitted via normalized bound execution input
    with bind_resource_operation(bound):
        res = await tool.execute(bound.execution_input, {})
        assert res["exit_code"] == 0
        assert res["output"] == "project A contents"

        # project_b was not declared in the bound operation
        res_dispute = await tool.execute(json.dumps({"path": str(other_file)}), {})
        assert res_dispute["exit_code"] == 1
        assert "not declared" in res_dispute["error"] or "sensitive" in res_dispute["error"]


# 6. Binary or invalid text handling
@pytest.mark.asyncio
async def test_read_file_rejects_binary_artifact_extensions(workspace_env):
    tool = ReadFileTool()

    for ext in [".png", ".jpg", ".zip", ".mp3", ".tar", ".gz", ".exe", ".wasm", ".bin"]:
        p = workspace_env / f"file{ext}"
        p.write_bytes(b"\x7fELF\x02\x01\x01\x00")
        res = await tool.execute(json.dumps({"path": f"file{ext}"}), {})
        assert res["exit_code"] == 1
        assert "cannot read binary" in res["error"]
        assert f"/workspace/file{ext}" in res["error"]


@pytest.mark.asyncio
async def test_read_file_rejects_arbitrary_binary_content_with_null_bytes(workspace_env):
    target = workspace_env / "data.dat"
    target.write_bytes(b"header\x00data\xff\xfe")

    tool = ReadFileTool()
    res = await tool.execute(json.dumps({"path": "data.dat"}), {})
    assert res["exit_code"] == 1
    assert "cannot read binary" in res["error"]


@pytest.mark.asyncio
async def test_read_file_non_utf8_text_uses_replacement_characters(workspace_env):
    # Latin-1 encoded text without null bytes
    target = workspace_env / "latin1.txt"
    target.write_bytes(b"Caf\xe9 and na\xefve.\n")

    tool = ReadFileTool()
    res = await tool.execute(json.dumps({"path": "latin1.txt"}), {})
    assert res["exit_code"] == 0
    assert "Caf\ufffd and na\ufffdve." in res["output"]


# 7. Large-file limits and bounded output
@pytest.mark.asyncio
async def test_read_file_large_file_bounded_truncation(workspace_env):
    target = workspace_env / "large.txt"
    target.write_text("X" * (MAX_READ_CHARS + 5000), encoding="utf-8")

    tool = ReadFileTool()
    res = await tool.execute(json.dumps({"path": "large.txt"}), {})
    assert res["exit_code"] == 0
    assert len(res["output"]) <= MAX_READ_CHARS + 100
    assert f"[truncated at {MAX_READ_CHARS} chars]" in res["output"]


@pytest.mark.asyncio
async def test_read_file_single_oversized_line_with_limit_bounded(workspace_env):
    target = workspace_env / "single_long_line.txt"
    target.write_text("A" * 60000 + "\n", encoding="utf-8")

    tool = ReadFileTool()
    res = await tool.execute(json.dumps({"path": "single_long_line.txt", "offset": 1, "limit": 1}), {})
    assert res["exit_code"] == 0
    assert len(res["output"]) <= MAX_READ_CHARS + 100
    assert f"[truncated at {MAX_READ_CHARS} chars]" in res["output"]


# 8. Concurrent filesystem changes (TOCTOU)
@pytest.mark.asyncio
async def test_read_file_file_deleted_during_read(workspace_env, monkeypatch):
    target = workspace_env / "to_delete.txt"
    target.write_text("ready", encoding="utf-8")

    tool = ReadFileTool()

    # Simulate deletion right after resolve
    import src.tool_execution as tool_execution
    real_resolve = tool_execution._resolve_tool_path

    def delete_on_resolve(raw):
        p = real_resolve(raw)
        if os.path.exists(p):
            os.unlink(p)
        return p

    monkeypatch.setattr(tool_execution, "_resolve_tool_path", delete_on_resolve)

    res = await tool.execute(json.dumps({"path": "to_delete.txt"}), {})
    assert res["exit_code"] == 1
    assert "not found" in res["error"]
    assert "/workspace/to_delete.txt" in res["error"]


@pytest.mark.asyncio
async def test_read_file_symlink_swapped_to_outside_caught_before_open(workspace_env, tmp_path, monkeypatch):
    outside_file = tmp_path / "secret.txt"
    outside_file.write_text("external secret", encoding="utf-8")

    target_file = workspace_env / "swap.txt"
    target_file.write_text("legit", encoding="utf-8")

    tool = ReadFileTool()

    # Swap the resolved target to an outside symlink right after resolve
    import src.tool_execution as tool_execution
    real_resolve = tool_execution._resolve_tool_path

    def swap_on_resolve(raw):
        p = real_resolve(raw)
        os.unlink(p)
        os.symlink(outside_file, p)
        return p

    monkeypatch.setattr(tool_execution, "_resolve_tool_path", swap_on_resolve)

    res = await tool.execute(json.dumps({"path": "swap.txt"}), {})
    assert res["exit_code"] == 1
    assert "escaped the workspace" in res["error"]


# 9. Argument validation & accurate structured results
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid_input,error_substr",
    [
        ("{}", "path required"),
        ('{"path": ""}', "path required"),
        ('{"path": "   "}', "path required"),
        ('{"path": 12345}', "path required"),
        ('{"path": "a.txt\\n/etc/passwd"}', "single-line string"),
        ('{"path": "a.txt\\r/etc/passwd"}', "single-line string"),
        ('{"path": "a.txt", "offset": true}', "non-negative integers"),
        ('{"path": "a.txt", "offset": -1}', "non-negative integers"),
        ('{"path": "a.txt", "limit": true}', "non-negative integers"),
        ('{"path": "a.txt", "limit": -5}', "non-negative integers"),
        ('{"path": "a.txt", "offset": "bad"}', "non-negative integers"),
        ("[1, 2, 3]", "expected a JSON object"),
        ('{"path":"broken"', "valid JSON arguments"),
    ],
)
async def test_read_file_argument_validation(workspace_env, invalid_input, error_substr):
    tool = ReadFileTool()
    res = await tool.execute(invalid_input, {})
    assert res["exit_code"] == 1
    assert error_substr in res["error"]


# 10. Cancellation handling
@pytest.mark.asyncio
async def test_read_file_cancellation_propagates(workspace_env):
    target = workspace_env / "test.txt"
    target.write_text("content", encoding="utf-8")

    tool = ReadFileTool()

    task = asyncio.create_task(tool.execute(json.dumps({"path": "test.txt"}), {}))
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task


# 11. Remediation: F-01 Single-Descriptor and TOCTOU Regression Coverage
@pytest.mark.asyncio
async def test_read_file_f01_single_descriptor_prevents_replacement_race(workspace_env, monkeypatch):
    """F-01 reproduction: verify file replacement between open and read cannot alter content."""
    target = workspace_env / "target.txt"
    target.write_text("original content\n", encoding="utf-8")

    replacement = workspace_env / "replacement.txt"
    replacement.write_text("REPLACED CONTENT\n", encoding="utf-8")

    tool = ReadFileTool()

    # Intercept os.fdopen so that immediately upon acquiring the descriptor,
    # the target path on disk is replaced with replacement.txt.
    real_fdopen = os.fdopen
    swap_occurred = []

    def swapping_fdopen(fd, *args, **kwargs):
        stream = real_fdopen(fd, *args, **kwargs)
        if not swap_occurred:
            os.replace(str(replacement), str(target))
            swap_occurred.append(True)
        return stream

    monkeypatch.setattr(os, "fdopen", swapping_fdopen)

    res = await tool.execute(json.dumps({"path": "target.txt"}), {})
    assert swap_occurred == [True]
    assert res["exit_code"] == 0
    # Crucial assertion: single-descriptor reading returns the original content,
    # proving the double-open race is closed.
    assert res["output"] == "original content\n"


@pytest.mark.asyncio
async def test_read_file_f01_single_descriptor_call_count_and_no_reopen(workspace_env, monkeypatch):
    """Verify that file descriptor acquisition occurs exactly once and builtins.open is not used."""
    target = workspace_env / "single_fd.txt"
    target.write_text("line one\nline two\n", encoding="utf-8")

    tool = ReadFileTool()

    open_calls = []
    real_os_open = os.open

    def tracking_os_open(path, flags, *args, **kwargs):
        open_calls.append(str(path))
        return real_os_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "os_open" if hasattr(os, "os_open") else "open", tracking_os_open)

    # In full read mode
    res = await tool.execute(json.dumps({"path": "single_fd.txt"}), {})
    assert res["exit_code"] == 0
    assert len(open_calls) == 1

    # In offset/limit line range mode
    open_calls.clear()
    res_range = await tool.execute(json.dumps({"path": "single_fd.txt", "offset": 1, "limit": 1}), {})
    assert res_range["exit_code"] == 0
    assert len(open_calls) == 1


@pytest.mark.asyncio
async def test_read_file_symlink_swap_near_open_caught_by_o_nofollow(workspace_env, tmp_path, monkeypatch):
    """Verify that swapping target to a symlink right before os.open is blocked by O_NOFOLLOW."""
    outside_file = tmp_path / "outside_confidential.txt"
    outside_file.write_text("outside confidential data\n", encoding="utf-8")

    target = workspace_env / "target_swap.txt"
    target.write_text("inside content\n", encoding="utf-8")

    tool = ReadFileTool()

    real_os_open = os.open
    swapped = []

    def swap_before_open(path, flags, *args, **kwargs):
        if str(path) == str(target) and not swapped:
            os.unlink(str(target))
            os.symlink(str(outside_file), str(target))
            swapped.append(True)
        return real_os_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", swap_before_open)

    res = await tool.execute(json.dumps({"path": "target_swap.txt"}), {})
    assert swapped == [True]
    assert res["exit_code"] == 1
    # Must be blocked and sanitized without leaking raw host paths
    assert "outside confidential data" not in str(res)
    assert str(tmp_path) not in str(res)


@pytest.mark.asyncio
async def test_read_file_ancestor_dir_swap_caught_by_post_open_check(workspace_env, tmp_path, monkeypatch):
    """Verify that swapping an ancestor directory to an outside directory is caught post-open."""
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    outside_file = outside_dir / "item.txt"
    outside_file.write_text("sensitive outside data\n", encoding="utf-8")

    sub = workspace_env / "sub"
    sub.mkdir()
    target = sub / "item.txt"
    target.write_text("normal data\n", encoding="utf-8")

    tool = ReadFileTool()

    real_os_open = os.open
    swapped = []
    in_hook = False

    def swap_dir_before_open(path, flags, *args, **kwargs):
        nonlocal in_hook
        if not swapped and not in_hook and str(path) == str(target):
            in_hook = True
            try:
                shutil.rmtree(str(sub))
                os.symlink(str(outside_dir), str(sub))
                swapped.append(True)
            finally:
                in_hook = False
        return real_os_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", swap_dir_before_open)

    res = await tool.execute(json.dumps({"path": "sub/item.txt"}), {})
    assert swapped == [True]
    assert res["exit_code"] == 1
    assert "escaped the workspace" in res["error"]
    assert "sensitive outside data" not in str(res)


@pytest.mark.asyncio
async def test_read_file_descriptor_cleanup_on_all_paths(workspace_env, tmp_path):
    """Verify that file descriptors are never leaked on success, errors, or cancellation."""
    if not os.path.exists("/proc/self/fd"):
        pytest.skip("/proc/self/fd not supported on this platform")

    def count_fds():
        return len(os.listdir("/proc/self/fd"))

    tool = ReadFileTool()

    # 1. Successful read
    f1 = workspace_env / "f1.txt"
    f1.write_text("sample content", encoding="utf-8")
    before = count_fds()
    res = await tool.execute(json.dumps({"path": "f1.txt"}), {})
    assert res["exit_code"] == 0
    assert count_fds() == before

    # 2. File not found
    before = count_fds()
    res = await tool.execute(json.dumps({"path": "nonexistent.txt"}), {})
    assert res["exit_code"] == 1
    assert count_fds() == before

    # 3. Directory
    sub = workspace_env / "somedir"
    sub.mkdir()
    before = count_fds()
    res = await tool.execute(json.dumps({"path": "somedir"}), {})
    assert res["exit_code"] == 1
    assert count_fds() == before

    # 4. Binary file with NUL byte
    bin_file = workspace_env / "binary.bin"
    bin_file.write_bytes(b"data\x00moredata")
    before = count_fds()
    res = await tool.execute(json.dumps({"path": "binary.bin"}), {})
    assert res["exit_code"] == 1
    assert count_fds() == before


# 12. F-02 Remediation: .dat Extension Handling
@pytest.mark.asyncio
async def test_read_file_textual_dat_file_allowed(workspace_env):
    """Verify that legitimate textual .dat files are successfully read (F-02)."""
    dat_file = workspace_env / "config.dat"
    dat_file.write_text("server=127.0.0.1\nport=8080\nenabled=true\n", encoding="utf-8")

    tool = ReadFileTool()
    res = await tool.execute(json.dumps({"path": "config.dat"}), {})
    assert res["exit_code"] == 0
    assert "server=127.0.0.1" in res["output"]
    assert "enabled=true" in res["output"]


@pytest.mark.asyncio
async def test_read_file_binary_dat_file_rejected_by_nul_detection(workspace_env):
    """Verify that binary .dat files with NUL bytes are rejected by binary probe (F-02)."""
    dat_file = workspace_env / "raw_records.dat"
    dat_file.write_bytes(b"\x00\x01\x02binarypayload\x00")

    tool = ReadFileTool()
    res = await tool.execute(json.dumps({"path": "raw_records.dat"}), {})
    assert res["exit_code"] == 1
    assert "cannot read binary file" in res["error"]
    assert "/workspace/raw_records.dat" in res["error"]


# 13. F-04 Remediation: Fail-Closed Post-Open Descriptor Confinement
@pytest.mark.asyncio
async def test_read_file_f04_proc_fd_missing_fails_closed(workspace_env, monkeypatch):
    """Verify that if /proc/self/fd is missing or unreadable, read_file fails closed without reading content."""
    target = workspace_env / "sensitive_candidate.txt"
    target.write_text("should never be read", encoding="utf-8")

    tool = ReadFileTool()

    real_exists = os.path.exists

    def mock_exists(p):
        if str(p).startswith("/proc/self/fd/"):
            return False
        return real_exists(p)

    monkeypatch.setattr(os.path, "exists", mock_exists)

    res = await tool.execute(json.dumps({"path": "sensitive_candidate.txt"}), {})
    assert res["exit_code"] == 1
    assert "Required descriptor inspection facility" in res["error"]
    assert "unavailable" in res["error"]
    assert "should never be read" not in str(res)
    assert str(workspace_env) not in str(res)


@pytest.mark.asyncio
async def test_read_file_f04_descriptor_resolution_failure_fails_closed(workspace_env, monkeypatch):
    """Verify that if resolving /proc/self/fd raises OSError, read_file fails closed without reading content."""
    target = workspace_env / "resolve_fail.txt"
    target.write_text("secret payload", encoding="utf-8")

    tool = ReadFileTool()

    real_realpath = os.path.realpath

    def mock_realpath(p):
        if str(p).startswith("/proc/self/fd/"):
            raise OSError(f"Simulated descriptor resolution failure for {target}")
        return real_realpath(p)

    monkeypatch.setattr(os.path, "realpath", mock_realpath)

    res = await tool.execute(json.dumps({"path": "resolve_fail.txt"}), {})
    assert res["exit_code"] == 1
    assert "Simulated descriptor resolution failure for /workspace/resolve_fail.txt" in res["error"]
    assert "secret payload" not in str(res)
    assert str(workspace_env) not in str(res)


@pytest.mark.asyncio
async def test_read_file_f04_fd_closed_on_descriptor_inspection_failure(workspace_env, monkeypatch):
    """Verify that file descriptor is reliably closed when descriptor inspection fails."""
    if not os.path.exists("/proc/self/fd"):
        pytest.skip("/proc/self/fd not supported on this platform")

    target = workspace_env / "cleanup_check.txt"
    target.write_text("content", encoding="utf-8")

    tool = ReadFileTool()

    def count_fds():
        return len(os.listdir("/proc/self/fd"))

    before = count_fds()

    # 1. Missing /proc/self/fd check
    real_exists = os.path.exists
    monkeypatch.setattr(
        os.path,
        "exists",
        lambda p: False if str(p).startswith("/proc/self/fd/") else real_exists(p),
    )

    res = await tool.execute(json.dumps({"path": "cleanup_check.txt"}), {})
    assert res["exit_code"] == 1
    assert count_fds() == before

    # 2. Resolution failure
    real_realpath = os.path.realpath
    monkeypatch.setattr(
        os.path,
        "realpath",
        lambda p: (_ for _ in ()).throw(OSError("Resolution failure"))
        if str(p).startswith("/proc/self/fd/")
        else real_realpath(p),
    )

    res2 = await tool.execute(json.dumps({"path": "cleanup_check.txt"}), {})
    assert res2["exit_code"] == 1
    assert count_fds() == before


@pytest.mark.asyncio
async def test_read_file_f04_no_content_read_when_confinement_fails(workspace_env, monkeypatch):
    """Verify that stream read is never invoked if descriptor destination escapes workspace."""
    target = workspace_env / "escape_attempt.txt"
    target.write_text("protected content", encoding="utf-8")

    tool = ReadFileTool()

    # Simulate /proc/self/fd pointing outside the workspace
    monkeypatch.setattr(os.path, "realpath", lambda p: "/etc/shadow" if str(p).startswith("/proc/self/fd/") else p)

    # Monkeypatch os.fdopen to observe that stream creation/read is never reached on confinement failure
    fdopen_called = []
    real_fdopen = os.fdopen

    def tracking_fdopen(*args, **kwargs):
        fdopen_called.append(True)
        return real_fdopen(*args, **kwargs)

    monkeypatch.setattr(os, "fdopen", tracking_fdopen)

    res = await tool.execute(json.dumps({"path": "escape_attempt.txt"}), {})
    assert res["exit_code"] == 1
    assert "escaped the workspace" in res["error"]
    assert len(fdopen_called) == 0
    assert "protected content" not in str(res)

