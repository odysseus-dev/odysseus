import json
from pathlib import Path

import pytest

from src.agent_tools.filesystem_tools import ApplyPatchTool
import src.agent_tools.filesystem_tools as filesystem_tools


@pytest.mark.asyncio
async def test_apply_patch_rolls_back_every_file_when_commit_fails(
    monkeypatch,
    tmp_path: Path,
):
    first = tmp_path / "first.txt"
    second = tmp_path / "second.txt"
    first.write_text("before first\n", encoding="utf-8")
    second.write_text("before second\n", encoding="utf-8")
    patch_text = """*** Begin Patch
*** Update File: first.txt
@@
-before first
+after first
*** Update File: second.txt
@@
-before second
+after second
*** End Patch"""

    import src.tool_execution as tool_execution

    monkeypatch.setattr(
        tool_execution,
        "_resolve_tool_path",
        lambda path: str(tmp_path / path),
    )
    original_replace = filesystem_tools.os.replace
    calls = 0

    def fail_during_second_install(source, destination):
        nonlocal calls
        calls += 1
        if calls == 4:
            raise OSError("simulated second-file commit failure")
        return original_replace(source, destination)

    monkeypatch.setattr(filesystem_tools.os, "replace", fail_during_second_install)

    result = await ApplyPatchTool().execute(
        json.dumps({"patch": patch_text}),
        {},
    )

    assert result["exit_code"] == 1
    assert "simulated second-file commit failure" in result["error"]
    assert first.read_text(encoding="utf-8") == "before first\n"
    assert second.read_text(encoding="utf-8") == "before second\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("without_dir_fd", [False, True])
async def test_bound_patch_restores_preimages_on_second_publication_failure(monkeypatch, tmp_path, without_dir_fd):
    from src.agent_runtime.authority import ExactOperation
    from src.agent_runtime.resource_binding import bind_resource_operation, resolve_filesystem_operation
    from src.agent_runtime.resources import FilesystemRoot

    if without_dir_fd:
        monkeypatch.setattr(filesystem_tools.os, "supports_dir_fd", set())
    paths = [tmp_path / "first.txt", tmp_path / "second.txt"]
    for path in paths:
        path.write_text("before\n")
    patch = "".join(f"*** Update File: {path.name}\n@@\n-before\n+after\n" for path in paths)
    operation = ExactOperation.normalize("apply_patch", json.dumps({
        "patch_text": f"*** Begin Patch\n{patch}*** End Patch",
    }))
    bound = resolve_filesystem_operation(operation, roots=(FilesystemRoot.seal(tmp_path),),
                                         workspace=str(tmp_path))
    link = filesystem_tools.os.link

    def fail_second_install(source, target, **kwargs):
        if Path(target).name == "second.txt" and not Path(source).name.startswith(".odysseus-patch-backup-"):
            raise OSError("second install failed")
        return link(source, target, **kwargs)

    monkeypatch.setattr(filesystem_tools.os, "link", fail_second_install)
    with bind_resource_operation(bound):
        result = await ApplyPatchTool().execute(bound.execution_input, {})

    assert result["patch_rollback"] == "restored_locally"
    assert result["effect_uncertain"] is False
    assert {path.name: path.read_text() for path in tmp_path.iterdir()} == {
        "first.txt": "before\n", "second.txt": "before\n",
    }
