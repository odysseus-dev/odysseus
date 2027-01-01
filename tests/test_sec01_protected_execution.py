"""Contained execution in a protected workspace over a disposable view (SEC-01).

The view is exported through the real broker, the command's changes are
compared with the snapshot and returned as an exact ``apply_patch`` proposal,
and nothing reaches the workspace until that patch is admitted by the broker.
The offline runner cannot nest bubblewrap, so these tests replace only the
spawned command with a handler that edits the view the way a command would;
the mount mapping itself is asserted on the bubblewrap argv, and a host
without a filesystem boundary refuses to run in a view at all.
"""
import hashlib
import json
import os
import socket

import pytest

from src import containment
from src.workspace_broker import execution
from tests.approval_security_helpers import security_admin  # noqa: F401  (fixture)
from tests.test_canonical_execution_candidate import candidate  # noqa: F401  (fixture)
from tests.test_sec01_protected_patch_dispatch import _authority, _run, _start, _stop, protected  # noqa: F401

pytestmark = pytest.mark.skipif(not hasattr(socket, "SOCK_SEQPACKET"), reason="Linux packet transport")


@pytest.fixture(autouse=True)
def _external_context_gate_enabled(monkeypatch):
    """Keep dev's prompt-injection gate assertions under safeguard-on mode."""
    import src.settings as settings_mod
    orig_get_setting = settings_mod.get_setting
    monkeypatch.setattr(
        settings_mod,
        "get_setting",
        lambda key, default=None: True if key == "external_untrusted_context_gate" else orig_get_setting(key, default),
    )


def _view(mount):
    source = containment.workspace_view_source(mount.scope.app_path)
    assert source and source != mount.scope.app_path
    return source


@pytest.fixture
def tree(protected):
    mount, workspace, effects, server = protected
    (workspace / "app.py").write_text("def add(a, b):\n    return a - b\n")
    (workspace / "keep.txt").write_text("unchanged\n")
    (workspace / "gone.txt").write_text("delete me\n")
    (workspace / "run.sh").write_text("#!/bin/sh\necho hi\n")
    (workspace / "run.sh").chmod(0o700)
    (workspace / "crlf.txt").write_bytes(b"a\r\nb\r\n")
    (workspace / ".env").write_text("SECRET=1\n")
    (workspace / ".git").mkdir()
    (workspace / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    return mount, workspace, effects, server


async def _export(mount, tmp_path):
    root = tmp_path / "export"
    root.mkdir(mode=0o700)
    authority = _authority(mount.scope.app_path, "bash")
    return str(root), await execution.export_view(mount, authority, str(root))


async def test_view_is_a_faithful_snapshot_without_sensitive_files(tree, tmp_path):
    mount, workspace, _, _ = tree
    root, manifest = await _export(mount, tmp_path)
    view = os.path.join(root, "view")
    assert open(os.path.join(view, "app.py")).read() == "def add(a, b):\n    return a - b\n"
    assert os.access(os.path.join(view, "run.sh"), os.X_OK)
    assert open(os.path.join(view, ".git", "HEAD")).read().startswith("ref:")
    assert not os.path.exists(os.path.join(view, ".env")) and ".env" not in manifest
    assert not os.path.exists(os.path.join(view, ".broker"))
    assert set(manifest) >= {"app.py", "keep.txt", "gone.txt", "run.sh", "crlf.txt", ".git/HEAD"}


async def test_changes_become_an_exact_patch(tree, tmp_path):
    from src.workspace_broker.authority import _apply_hunks, parse_patch

    mount, workspace, _, _ = tree
    root, manifest = await _export(mount, tmp_path)
    view = os.path.join(root, "view")
    with open(os.path.join(view, "app.py"), "w") as stream:
        stream.write("def add(a, b):\n    return a + b\n")
    os.unlink(os.path.join(view, "gone.txt"))
    os.makedirs(os.path.join(view, "pkg"))
    with open(os.path.join(view, "pkg", "new.py"), "w") as stream:
        stream.write("X = 1\n")
    with open(os.path.join(view, "nonl.txt"), "w") as stream:
        stream.write("no newline")
    with open(os.path.join(view, "blob.bin"), "wb") as stream:
        stream.write(b"\x00\xff")
    with open(os.path.join(view, "crlf.txt"), "wb") as stream:
        stream.write(b"a\r\nc\r\n")
    os.chmod(os.path.join(view, "run.sh"), 0o600)
    os.symlink("/etc/passwd", os.path.join(view, "link"))
    os.unlink(os.path.join(view, "keep.txt"))
    os.symlink("app.py", os.path.join(view, "keep.txt"))
    os.makedirs(os.path.join(view, "__pycache__"))
    with open(os.path.join(view, "__pycache__", "x.pyc"), "wb") as stream:
        stream.write(b"\x00")
    with open(os.path.join(view, ".git", "HEAD"), "w") as stream:
        stream.write("ref: refs/heads/other\n")
    with open(os.path.join(view, ".env"), "w") as stream:
        stream.write("SECRET=2\n")

    proposal = execution.propose_changes(root, manifest)
    assert proposal["changed"] == [("update", "app.py"), ("delete", "gone.txt"), ("add", "pkg/new.py")]
    skipped = dict(proposal["skipped"])
    assert set(skipped) == {"nonl.txt", "blob.bin", "crlf.txt", "run.sh", "link", "keep.txt", ".git/HEAD", ".env"}
    assert proposal["discarded"] == 1  # __pycache__/x.pyc
    operations = parse_patch(proposal["patch"])
    update = next(op for op in operations if op["path"] == "app.py")
    assert _apply_hunks("def add(a, b):\n    return a - b\n", update["hunks"], "app.py") == \
        "def add(a, b):\n    return a + b\n"
    assert (workspace / "app.py").read_text().endswith("a - b\n")  # nothing applied


@pytest.mark.parametrize("old, new", [
    ("a\nb\nc\n", "a\nB\nc\n"),
    ("x\n" * 50, "x\n" * 25 + "y\n" + "x\n" * 25),  # repeated context
    ("one", "one\ntwo\n"),
    ("one\n", "one"),
    ("", "first\n"),
    ("a\n\n\nb\n", "a\n\nb\n"),
    ("*** End Patch\n", "*** Begin Patch\n"),
    ("@@\n-x\n+y\n", "@@\n+x\n"),
])
def test_update_hunks_reproduce_the_new_text_exactly(old, new):
    from src.workspace_broker.authority import _apply_hunks, parse_patch

    lines = execution._update("f.txt", old, new)
    if lines is None:
        assert old == ""  # an empty original has no context to anchor a hunk
        return
    operations = parse_patch("\n".join(["*** Begin Patch", *lines, "*** End Patch"]))
    assert _apply_hunks(old, operations[0]["hunks"], "f.txt") == new


@pytest.fixture
async def admin_tree(security_admin, tmp_path, monkeypatch):
    """A protected workspace owned by an admin, so execution has a sealed launch scope."""
    from src.agent_runtime.authority import create_request_authority

    (security_admin / "app.py").write_text("def add(a, b):\n    return a - b\n")
    (security_admin / ".env").write_text("SECRET=1\n")
    mount, server = _start(security_admin, tmp_path / "state", tmp_path / "effects", monkeypatch)
    authority = create_request_authority(
        "Run the tests in my workspace and fix app.py.", owner="alice", session_id="session-1",
        workspace=str(security_admin), execution_allowed=True)
    try:
        yield mount, security_admin, tmp_path / "effects", authority
    finally:
        _stop(server)


async def test_dispatch_runs_in_the_view_and_writes_nothing(admin_tree, monkeypatch, tmp_path):
    import tempfile
    from src.agent_tools import TOOL_HANDLERS

    mount, workspace, effects, authority = admin_tree
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    seen = {}

    async def bash(content, context):
        view = _view(mount)
        seen["cwd_listing"] = sorted(os.listdir(view))
        with open(os.path.join(view, "app.py"), "w") as stream:
            stream.write("def add(a, b):\n    return a + b\n")
        return {"output": "1 passed", "exit_code": 0}

    monkeypatch.setitem(TOOL_HANDLERS, "bash", bash)
    result, journal = await _run(workspace, "bash", json.dumps({"command": "sed -i s/-/+/ app.py"}), effects,
                                 authority=authority)
    assert "app.py" in seen["cwd_listing"] and ".env" not in seen["cwd_listing"]
    assert (workspace / "app.py").read_text().endswith("a - b\n")
    view = result["workspace_view"]
    assert view["applied"] is False and view["changed"] == [["update", "app.py"]]
    assert "call apply_patch with exactly this patch_text" in result["output"]
    assert containment.workspace_view_source(mount.scope.app_path) is None  # view closed
    assert os.listdir(scratch) == []  # the disposable copy is gone

    # Keeping the change is an ordinary broker-admitted patch.
    patch, _ = await _run(workspace, "apply_patch", json.dumps({"patch_text": view["proposed_patch"]}), effects,
                          authority=authority)
    assert patch["operation_settlement"] == "verified_commit", patch
    assert (workspace / "app.py").read_text() == "def add(a, b):\n    return a + b\n"


async def test_unsupported_view_changes_are_reported_as_unpersisted(admin_tree, monkeypatch):
    from src.agent_tools import TOOL_HANDLERS

    mount, workspace, effects, authority = admin_tree

    async def bash(content, context):
        with open(os.path.join(_view(mount), "blob.bin"), "wb") as stream:
            stream.write(b"\0")
        return {"stdout": "command reported success", "stderr": "", "exit_code": 0}

    monkeypatch.setitem(TOOL_HANDLERS, "bash", bash)
    result, journal = await _run(workspace, "bash", "true", effects, authority=authority)
    assert result["exit_code"] == 1 and result["backend_reported_exit_code"] == 0
    assert "Nothing was written" in result["output"] and "blob.bin" in result["output"]
    assert not journal.actions[0].operation_succeeded and journal.actions[0].artifact_changes == []
    assert not (workspace / "blob.bin").exists()


async def test_unavailable_broker_refuses_before_the_command(admin_tree, monkeypatch):
    from src.agent_tools import TOOL_HANDLERS

    mount, workspace, effects, authority = admin_tree
    called = []

    async def bash(content, context):
        called.append(content)
        return {"output": "", "exit_code": 0}

    monkeypatch.setitem(TOOL_HANDLERS, "bash", bash)
    mount.poisoned = True
    result, _ = await _run(workspace, "bash", json.dumps({"command": "true"}), effects, authority=authority)
    assert result["failure_kind"] == "protected_view_unavailable" and not called


@pytest.mark.parametrize("marker", ["#!bg", "# background", "  @background"])
async def test_protected_workspace_refuses_detached_shell_before_launch(admin_tree, monkeypatch, marker):
    from src import bg_jobs

    _, workspace, effects, authority = admin_tree
    monkeypatch.setattr(bg_jobs, "launch", lambda *a, **k: pytest.fail("protected detached launch was reached"))
    result, journal = await _run(workspace, "bash", f"{marker}\ntrue", effects, authority=authority)
    assert result["failure_kind"] == "protected_workspace_unmediated"
    assert result["blocked"] and not journal.actions[0].execution_attempted


async def test_containment_refusal_does_not_claim_the_command_ran(admin_tree, monkeypatch):
    from src.agent_tools import TOOL_HANDLERS

    _, workspace, effects, authority = admin_tree

    async def refused(content, context):
        return {"error": "Containment unavailable. Command did not run.", "exit_code": 1,
                "containment": {"executed": False}}

    monkeypatch.setitem(TOOL_HANDLERS, "bash", refused)
    result, journal = await _run(workspace, "bash", "true", effects, authority=authority)
    assert result["error"] == "Containment unavailable. Command did not run."
    assert "workspace_view" not in result and not journal.actions[0].operation_succeeded


def test_bubblewrap_maps_the_view_at_the_logical_path(tmp_path):
    logical, copy = tmp_path / "app-workspace", tmp_path / "copy"
    logical.mkdir()
    copy.mkdir()
    spec = containment.agent_spec(str(logical), {}, 30)
    plain = containment._bwrap_prefix(spec)
    with containment.workspace_view(str(logical), str(copy)):
        mapped = containment._bwrap_prefix(spec)
        with pytest.raises(RuntimeError):
            with containment.workspace_view(str(logical), str(copy)):
                pass
    def binds(args):
        return [tuple(args[i + 1:i + 3]) for i, a in enumerate(args) if a == "--bind"]
    assert (str(logical), containment.WORKSPACE_MOUNT) in binds(plain)
    assert binds(mapped)[-2:] == [(str(copy), containment.WORKSPACE_MOUNT), (str(copy), str(logical))]
    assert str(logical) not in [src for src, _ in binds(mapped)]


def test_a_view_requires_the_filesystem_boundary_even_in_report_only_mode(tmp_path, monkeypatch):
    monkeypatch.setattr(containment, "CONTAINMENT_MODE", containment.MODE_REPORT_ONLY)
    monkeypatch.setattr(containment, "_select", lambda spec: (None, frozenset()))
    spec = containment.agent_spec(str(tmp_path), {}, 30)
    with containment.workspace_view(str(tmp_path), str(tmp_path)):
        with pytest.raises(containment.ContainmentUnavailable):
            containment.acquire(spec, owner="t")


async def test_auto_workflow_reads_tests_and_keeps_the_change(monkeypatch, security_admin, tmp_path):
    """Auto, protected workspace: read, run the tests in a view, apply the proposal; no card."""
    from dataclasses import replace
    from src.agent_runtime import execution_policy
    from src.agent_runtime.authority import create_request_authority
    from src.agent_tools import TOOL_HANDLERS
    from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
    from src.turn_contract import resolve_full_inventory_contract
    from tests.test_canonical_execution_candidate import call, frames, request, run, script

    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr("src.constants.DATA_DIR", str(data))
    (security_admin / "app.py").write_text("def add(a, b):\n    return a - b\n")
    mount, server = _start(security_admin, tmp_path / "state", tmp_path / "effects", monkeypatch)
    ran = []

    async def bash(content, context):
        view = _view(mount)
        ran.append(containment.network_isolation_required())
        with open(os.path.join(view, "app.py"), "w") as stream:
            stream.write("def add(a, b):\n    return a + b\n")
        return {"output": "1 passed", "exit_code": 0}

    monkeypatch.setitem(TOOL_HANDLERS, "bash", bash)
    digest = hashlib.sha256(b"def add(a, b):\n    return a - b\n").hexdigest()
    proposed = (f"*** Begin Patch\n*** Update File: app.py\n*** Expected SHA256: {digest}\n@@\n"
                " def add(a, b):\n-    return a - b\n"
                "+    return a + b\n \n*** End Patch")
    try:
        options = request(security_admin, "main")
        options["client_runtime_context"] = {}
        binding = execution_policy.set_policy("alice", options["session_id"], "auto",
                                              workspace=options["workspace"]).binding()
        text = "Fix add in app.py so the tests pass."
        options["messages"] = [{"role": "user", "content": text}]
        options["request_authority"] = create_request_authority(
            text, owner="alice", session_id=options["session_id"], workspace=options["workspace"],
            client_runtime_context={}, execution_allowed=True, autonomy=binding)
        names = {"read_file", "bash", "apply_patch"}
        schemas = [s for s in FUNCTION_TOOL_SCHEMAS if s["function"]["name"] in names]
        contract = resolve_full_inventory_contract(schemas=schemas, policy=options["tool_policy"])
        options["turn_contract"] = replace(contract, selection_mode=options["turn_contract"].selection_mode)
        options["max_rounds"] = 6
        script(monkeypatch, [
            frames(call("r1", "read_file", {"path": "app.py"})),
            frames(call("b1", "bash", {"command": "sed -i 's/a - b/a + b/' app.py && pytest -q"})),
            frames(call("p1", "apply_patch", {"patch_text": proposed})),
            frames(answer="Fixed."),
        ])
        _, events = await run(options, "main")
    finally:
        _stop(server)
    assert not [e for e in events if e.get("type") == "ask_user"]
    outputs = {e.get("tool"): e for e in events if e.get("type") == "tool_output"}
    assert outputs["bash"]["workspace_view"]["proposed_patch"] == proposed
    assert outputs["apply_patch"]["operation_settlement"] == "verified_commit", outputs["apply_patch"]
    assert (security_admin / "app.py").read_text() == "def add(a, b):\n    return a + b\n"
    assert ran == [True]  # lifted execution is network-isolated


def test_scratch_directory_is_created_in_the_view_not_the_logical_path(tmp_path):
    from src.agent_tools.subprocess_tools import _isolated_tmp_dir
    from src.constants import AGENT_ISOLATED_TMP_DIRNAME

    logical, copy = tmp_path / "app-workspace", tmp_path / "copy"
    logical.mkdir()
    copy.mkdir()
    with containment.workspace_view(str(logical), str(copy)):
        path = _isolated_tmp_dir(str(logical))
    assert path == str(logical / AGENT_ISOLATED_TMP_DIRNAME)  # what the contained command sees
    assert (copy / AGENT_ISOLATED_TMP_DIRNAME).is_dir()
    assert not (logical / AGENT_ISOLATED_TMP_DIRNAME).exists()
    assert execution._ignored(f"{AGENT_ISOLATED_TMP_DIRNAME}/scratch.txt")


async def test_auto_follow_up_after_an_ask_card_in_a_protected_workspace(monkeypatch, security_admin, tmp_path):
    """The guest sequence offline: Ask stops at the card; Auto over that history continues."""
    from dataclasses import replace
    from src.agent_runtime import execution_policy
    from src.agent_runtime.authority import create_request_authority
    from src.tool_history import project_tool_history
    from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
    from src.turn_contract import resolve_full_inventory_contract
    from tests.test_canonical_execution_candidate import call, frames, request, run, script

    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr("src.constants.DATA_DIR", str(data))
    (security_admin / "draft.txt").write_text("newer\nbody\n")
    _, server = _start(security_admin, tmp_path / "state", tmp_path / "effects", monkeypatch)
    text = 'Read draft.txt in my workspace, then change the first line from "newer" to "newest".'
    patch = "*** Begin Patch\n*** Update File: draft.txt\n@@\n-newer\n+newest\n*** End Patch"

    def turn(binding, messages, taint=None):
        options = request(security_admin, "main")
        options["client_runtime_context"] = {}
        if taint is not None:  # as the chat route forwards a retired card's taint
            options["external_untrusted_context_seen"], options["external_origin_seen"] = taint
        options["messages"] = messages
        options["request_authority"] = create_request_authority(
            text, owner="alice", session_id=options["session_id"], workspace=options["workspace"],
            client_runtime_context={}, execution_allowed=True, autonomy=binding)
        schemas = [s for s in FUNCTION_TOOL_SCHEMAS if s["function"]["name"] in {"read_file", "apply_patch"}]
        contract = resolve_full_inventory_contract(schemas=schemas, policy=options["tool_policy"])
        options["turn_contract"] = replace(contract, selection_mode=options["turn_contract"].selection_mode)
        options["max_rounds"] = 4
        script(monkeypatch, [frames(call("r", "read_file", {"path": "draft.txt"})),
                             frames(call("p", "apply_patch", {"patch_text": patch})), frames(answer="ok")])
        return options

    try:
        _, events = await run(turn(None, [{"role": "user", "content": text}]), "main")
        assert len([e for e in events if e.get("type") == "ask_user"]) == 1
        stored = next(e["data"] for e in events if e.get("type") == "metrics")["tool_events"]
        session = request(security_admin, "main")["session_id"]
        from src.tool_approvals import tool_approval_store
        taint = tool_approval_store.retire_for_session_with_origin(owner="alice", session_id=session)
        assert taint == (True, False), "the card's taint came only from the workspace"
        binding = execution_policy.set_policy("alice", session, "auto", workspace=str(security_admin)).binding()
        history = project_tool_history([
            {"role": "user", "content": text},
            {"role": "assistant", "content": "Waiting.", "metadata": {"tool_events": stored}},
            {"role": "user", "content": text}])
        _, events = await run(turn(binding, history, taint), "main")
    finally:
        _stop(server)
    assert not [e for e in events if e.get("type") == "ask_user"], [
        e for e in events if e.get("type") == "tool_output"]
    assert (security_admin / "draft.txt").read_text() == "newest\nbody\n"
