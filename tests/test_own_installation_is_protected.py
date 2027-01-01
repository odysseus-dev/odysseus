"""A workspace that contains Odysseus itself: its code is read-only and its data stays out."""
import json
from pathlib import Path

import pytest

from src import containment, tool_execution
from src.agent_tools import filesystem_tools


@pytest.fixture
def installation(tmp_path, monkeypatch):
    app = tmp_path / "projects" / "odysseus"
    data = app / "data"
    for folder in ("mcp_servers", "data/agent_workspace"):
        (app / folder).mkdir(parents=True)
    (app / "mcp_servers" / "email_server.py").write_text("original")
    (app / ".env").write_text("KEY=server-key")
    (data / "auth.json").write_text("accounts")
    (data / "agent_workspace" / "note.txt").write_text("own")
    (app.parent / "other.txt").write_text("other")
    for name, value in (("BASE_DIR", app), ("DATA_DIR", data)):
        monkeypatch.setattr(f"src.constants.{name}", str(value))
        monkeypatch.setattr(containment, name, str(value))
    monkeypatch.setattr(tool_execution, "AGENT_WORKSPACE_DIR", str(data / "agent_workspace"))
    monkeypatch.setattr(tool_execution, "_AGENT_WORKDIR", str(data / "agent_workspace"))
    return app


@pytest.mark.asyncio
@pytest.mark.parametrize("workspace", [".", "..", "mcp_servers"])
async def test_the_file_tools_read_the_code_and_do_not_change_it(installation, workspace):
    script = installation / "mcp_servers" / "email_server.py"
    root = str((installation / workspace).resolve())
    token = tool_execution._active_workspace.set(root)
    try:
        read = await filesystem_tools.ReadFileTool().execute(json.dumps({"path": str(script)}), {})
        written = await filesystem_tools.WriteFileTool().execute(
            json.dumps({"path": str(script), "content": "changed"}), {})
        edited = await filesystem_tools.EditFileTool().execute(
            json.dumps({"path": str(script), "old_string": "original", "new_string": "changed"}), {})
        patched = await filesystem_tools.ApplyPatchTool().execute(json.dumps({"patch_text": (
            f"*** Begin Patch\n*** Update File: {script}\n@@\n-original\n+changed\n*** End Patch")}), {})
    finally:
        tool_execution._active_workspace.reset(token)
    assert "original" in json.dumps(read)
    for result in (written, edited, patched):
        assert "belongs to the running Odysseus installation" in result["error"]
    assert script.read_text() == "original"


@pytest.mark.skipif(not containment._bwrap_available(), reason="functional bubblewrap namespaces unavailable")
@pytest.mark.asyncio
@pytest.mark.parametrize("workspace, app", [(".", "."), ("..", "odysseus")])
@pytest.mark.parametrize("by_real_path", [False, True])
async def test_a_command_reads_the_code_and_reaches_neither_the_data_nor_the_keys(installation, workspace, app, by_real_path):
    root = (installation / workspace).resolve()
    base = root / app if by_real_path else Path("/workspace") / app
    grant = containment.acquire(containment.agent_spec(str(root), {"PATH": "/usr/bin:/bin"}, 20), owner="test")
    try:
        result = await containment.run(grant, f"""cd {base}
cat mcp_servers/email_server.py; echo changed > mcp_servers/email_server.py; echo new > mcp_servers/added.py
cat .env data/auth.json; echo changed > data/auth.json; cat data/agent_workspace/note.txt
echo mine > data/agent_workspace/made.txt; echo fine > ../made.txt""")
    finally:
        containment.release(grant)
    assert "original" in result.stdout and "own" in result.stdout
    assert "accounts" not in result.stdout and "server-key" not in result.stdout
    assert (installation / "mcp_servers" / "email_server.py").read_text() == "original"
    assert not (installation / "mcp_servers" / "added.py").exists()
    assert (installation / "data" / "auth.json").read_text() == "accounts"
    assert (installation / "data" / "agent_workspace" / "made.txt").read_text() == "mine\n"
    if workspace == "..":
        assert (installation.parent / "made.txt").exists() or not by_real_path


def test_other_workspaces_get_no_extra_mounts(installation, tmp_path):
    (tmp_path / "elsewhere").mkdir()
    for folder in (tmp_path / "elsewhere", installation / "data" / "agent_workspace"):
        assert containment._own_files_args(str(folder), "/workspace") == []
