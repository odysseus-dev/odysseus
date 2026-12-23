"""Protected-workspace execution under the real bubblewrap boundary (SEC-01).

Runs only where unprivileged bubblewrap works (a developer host, not the
nested offline runner or the minimal broker guest). Nothing is substituted:
the dispatcher exports the view through the broker, bubblewrap maps it at the
logical workspace path, a real shell edits it, and the change comes back as
an exact patch that only the broker can apply.
"""
import json
import os
import shutil
import subprocess

import pytest

from src import containment
from tests.approval_security_helpers import security_admin  # noqa: F401  (fixture)
from tests.test_canonical_execution_candidate import candidate  # noqa: F401  (fixture)
from tests.test_sec01_protected_execution import admin_tree  # noqa: F401  (fixture)
from tests.test_sec01_protected_patch_dispatch import _run


def _bubblewrap_works():
    binary = shutil.which("bwrap")
    if not binary:
        return False
    try:
        return subprocess.run([binary, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
                               "--unshare-all", "--die-with-parent", "true"],
                              capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


pytestmark = pytest.mark.skipif(not _bubblewrap_works(), reason="unprivileged bubblewrap is unavailable here")


async def test_real_shell_edits_only_the_view_and_the_patch_keeps_it(admin_tree, monkeypatch, tmp_path):
    import tempfile

    mount, workspace, effects, authority = admin_tree
    (workspace / "notes.txt").write_text("first\n")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    spec = containment.agent_spec(str(workspace), {}, 30)
    mechanism, _ = containment._select(spec)
    assert mechanism is not None and mechanism.name == "bubblewrap", mechanism

    # Relative paths: the command starts in the workspace, and the bash tool
    # remaps absolute /tmp paths, where this test's workspace lives.
    command = (
        "pwd && ls -A && "
        "sed -i 's/a - b/a + b/' app.py && printf 'added\\n' > new.txt && rm notes.txt && "
        "printf 'escaped\\n' > \"$PWD/direct.txt\" && "
        "(cat .env 2>/dev/null || echo no-env) && (ls .broker 2>/dev/null || echo no-broker)"
    )
    result, _ = await _run(workspace, "bash", command, effects, authority=authority)
    output = result.get("output", "")
    assert result.get("exit_code") == 0, json.dumps(result, default=str)[:3000]
    summary, separator, shell_output = output.partition("\n\n")
    assert separator and summary.startswith("[protected workspace]")
    lines = [line for line in shell_output.splitlines()
             if not line.startswith(("STDERR:", "Failed to create"))]
    assert lines[0] in {str(workspace), containment.WORKSPACE_MOUNT}  # never the disposable copy
    assert "no-env" in lines and "no-broker" in lines and ".env" not in lines and ".broker" not in lines

    # Nothing reached the protected tree.
    assert (workspace / "app.py").read_text().endswith("a - b\n")
    assert (workspace / "notes.txt").exists()
    assert not (workspace / "new.txt").exists() and not (workspace / "direct.txt").exists()
    view = result["workspace_view"]
    assert sorted(map(tuple, view["changed"])) == [
        ("add", "direct.txt"), ("add", "new.txt"), ("delete", "notes.txt"), ("update", "app.py")]
    assert os.listdir(scratch) == []
    assert containment.workspace_view_source(mount.scope.app_path) is None

    patch, _ = await _run(workspace, "apply_patch", json.dumps({"patch_text": view["proposed_patch"]}), effects,
                          authority=authority)
    assert patch["operation_settlement"] == "verified_commit", patch
    assert (workspace / "app.py").read_text().endswith("a + b\n")
    assert (workspace / "new.txt").read_text() == "added\n"
    assert not (workspace / "notes.txt").exists()


async def test_real_shell_cannot_reach_the_network_or_the_host_tree(admin_tree, monkeypatch, tmp_path):
    import tempfile

    mount, workspace, effects, authority = admin_tree
    outside = tmp_path / "outside.txt"
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    command = (f"(printf x > {outside} 2>/dev/null && echo wrote-outside || echo outside-denied); "
               "(python3 -c 'import socket; socket.create_connection((\"1.1.1.1\", 53), 2)' "
               "2>/dev/null && echo net-open || echo net-denied)")
    monkeypatch.setattr(containment, "network_isolation_required", lambda: True)
    result, _ = await _run(workspace, "bash", command, effects, authority=authority)
    output = result.get("output", "")
    assert "outside-denied" in output and not outside.exists(), output
    assert "net-denied" in output, output
