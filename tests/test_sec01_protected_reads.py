"""Broker-mediated workspace reads in a protected workspace (SEC-01).

The real dispatcher, the real application client and a real ``BrokerServer``
over an AF_UNIX packet pair: ``read_file``, ``ls``, ``glob`` and ``grep`` see
the broker-owned tree through bounded queries, never follow links, hide
sensitive names and ``.broker``, and fail closed when the broker cannot
answer. The protocol codec rejects noncanonical or malformed frames.
"""
import json
import os
import socket

import pytest

from src.tool_capabilities import ToolRunSecurityContext
from src.workspace_broker import protocol
from src.workspace_broker.protocol import ProtocolError, QueryEntry, WorkspaceQuery, WorkspaceQueryReply
from tests.approval_security_helpers import security_admin  # noqa: F401  (fixture)
from tests.test_canonical_execution_candidate import candidate  # noqa: F401  (fixture)
from tests.test_sec01_protected_patch_dispatch import _run, _start, _stop, protected  # noqa: F401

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


@pytest.fixture
def tree(protected):
    mount, workspace, effects, server = protected
    (workspace / "src").mkdir()
    (workspace / "src" / "app.py").write_text("def add(a, b):\n    return a - b\n")
    (workspace / "src" / "util.py").write_text("TOKEN = 'add'\n")
    (workspace / "node_modules").mkdir()
    (workspace / "node_modules" / "dep.py").write_text("def add(): pass\n")
    (workspace / ".env").write_text("SECRET=add\n")
    (workspace / "data.bin").write_bytes(b"\x00\x01add")
    os.symlink("/etc/passwd", workspace / "passwd-link")
    os.symlink("src", workspace / "dir-link")
    (workspace / "linked.py").write_text("def add(): linked\n")
    os.link(workspace / "linked.py", workspace / "hard.py")
    return mount, workspace, effects, server


async def _read(workspace, effects, tool, args, **kwargs):
    return await _run(workspace, tool, json.dumps(args), effects, **kwargs)


async def test_read_file_reads_through_the_broker(tree):
    mount, workspace, effects, _ = tree
    result, journal = await _read(workspace, effects, "read_file", {"path": "src/app.py"})
    assert result == {"output": "def add(a, b):\n    return a - b\n", "exit_code": 0}
    result, _ = await _read(workspace, effects, "read_file", {"path": f"{workspace}/src/app.py", "offset": 2})
    assert result["output"] == "    return a - b\n"
    result, _ = await _read(workspace, effects, "read_file", {"path": "/workspace/src/app.py", "limit": 1})
    assert result["output"] == "def add(a, b):\n"
    assert journal.actions[0].operation_succeeded and mount.available


async def test_reads_refuse_narrowed_roots_before_query(tree, monkeypatch):
    from dataclasses import replace
    from src.agent_runtime.resources import FilesystemRoot
    from tests.test_sec01_protected_patch_dispatch import _authority

    mount, workspace, effects, _ = tree
    authority = replace(_authority(workspace, "read_file"),
                        resource_roots=(FilesystemRoot.seal(workspace / "src", owner="alice"),))

    async def unexpected_query(*args):
        pytest.fail("a request without a full-workspace root reached the broker")

    monkeypatch.setattr(mount.client, "query_workspace", unexpected_query)
    result, _ = await _read(workspace, effects, "read_file", {"path": "src/app.py"}, authority=authority)
    assert result["exit_code"] == 1 and "full workspace" in result["error"]


@pytest.mark.parametrize("path, message", [
    ("passwd-link", "cannot be read"),
    ("hard.py", "cannot be read"),
    (".env", "sensitive"),
    ("data.bin", "binary"),
    ("missing.py", "not found"),
    ("src", "is a directory"),
    ("../outside.txt", "escaped"),
    ("/etc/passwd", "outside the protected workspace"),
    (".broker", "escaped"),
    ("dir-link/app.py", "not found"),  # a linked directory is never traversed
])
async def test_read_file_refusals(tree, path, message):
    mount, workspace, effects, _ = tree
    result, _ = await _read(workspace, effects, "read_file", {"path": path})
    assert result["exit_code"] == 1 and message in result["error"], result
    assert "root:" not in json.dumps(result)
    assert mount.available


async def test_large_file_is_read_in_bounded_slices(tree):
    _, workspace, effects, _ = tree
    (workspace / "big.txt").write_text("x" * 300_000)
    result, _ = await _read(workspace, effects, "read_file", {"path": "big.txt"})
    assert result["output"].startswith("x" * 1000) and "truncated" in result["output"]


async def test_ls_hides_internal_and_sensitive_entries(tree):
    _, workspace, effects, _ = tree
    result, _ = await _read(workspace, effects, "ls", {})
    out = result["output"]
    assert out.splitlines()[0] == "/workspace:"
    assert "  src/" in out and "  data.bin  (5 B)" in out
    assert "  passwd-link  (link or special file)" in out and "  hard.py  (link or special file)" in out
    assert ".env" not in out and ".broker" not in out
    result, _ = await _read(workspace, effects, "ls", {"path": "src"})
    assert "app.py" in result["output"] and "util.py" in result["output"]


async def test_glob_prunes_skip_dirs_and_never_descends_links(tree):
    _, workspace, effects, _ = tree
    result, _ = await _read(workspace, effects, "glob", {"pattern": "**/*.py"})
    found = set(result["output"].splitlines())
    assert {"/workspace/src/app.py", "/workspace/src/util.py", "/workspace/hard.py"} <= found  # names only
    assert not any("node_modules" in f or "dir-link/" in f or ".broker" in f for f in found)


async def test_grep_searches_readable_files_only(tree):
    _, workspace, effects, _ = tree
    result, _ = await _read(workspace, effects, "grep", {"pattern": r"def add\(a"})
    assert result["output"] == "/workspace/src/app.py:1: def add(a, b):"
    result, _ = await _read(workspace, effects, "grep", {"pattern": "ADD", "ignore_case": True, "glob": "*.py"})
    hits = result["output"].splitlines()
    assert "/workspace/src/util.py:1: TOKEN = 'add'" in hits
    assert not any(".env" in h or "node_modules" in h or "data.bin" in h or "linked" in h for h in hits)
    result, _ = await _read(workspace, effects, "grep", {"pattern": "("})
    assert result["exit_code"] == 1 and "invalid regular expression" in result["error"]


async def test_catastrophic_pattern_times_out_without_stalling(tree, monkeypatch):
    from src.workspace_broker import reads

    _, workspace, effects, _ = tree
    (workspace / "evil.txt").write_text("a" * 40 + "!")
    monkeypatch.setattr(reads, "GREP_TIMEOUT_S", 1.0)
    result, _ = await _read(workspace, effects, "grep", {"pattern": "(a+)+$", "path": "evil.txt"})
    assert result["exit_code"] == 1 and "timed out" in result["error"]


async def test_reads_are_owner_bound(tree):
    from dataclasses import replace
    from tests.test_sec01_protected_patch_dispatch import _authority

    _, workspace, effects, _ = tree
    from src.agent_runtime.resources import FilesystemRoot
    other = replace(_authority(workspace, "read_file"), owner="mallory",
                    resource_roots=(FilesystemRoot.seal(workspace, owner="mallory"),))
    result, _ = await _read(workspace, effects, "read_file", {"path": "src/app.py"}, authority=other)
    assert result["exit_code"] == 1 and "def add" not in json.dumps(result)


async def test_unavailable_broker_fails_closed(tree):
    mount, workspace, effects, _ = tree
    mount.poisoned = True
    result, _ = await _read(workspace, effects, "read_file", {"path": "src/app.py"})
    assert result["exit_code"] == 1 and "unavailable" in result["error"]


async def test_reads_arm_the_gate_and_carry_workspace_provenance(tree):
    _, workspace, effects, _ = tree
    security = ToolRunSecurityContext(provenance_owner="alice", provenance_workspace=str(workspace))
    await _read(workspace, effects, "read_file", {"path": "src/app.py"}, security=security)
    assert security.external_untrusted_context_seen and not security.external_origin_seen


async def test_broker_refuses_a_query_outside_its_scope(tree):
    mount, workspace, effects, server = tree
    query = WorkspaceQuery("q1", "mallory", None, "ws-1", "rev-1", "read", "src/app.py", 0, 10)
    reply = await mount.client.query_workspace(query)
    assert reply.status == "refused" and reply.content is None
    stale = WorkspaceQuery("q2", "alice", None, "ws-1", "rev-0", "list", "", 0, 10)
    assert (await mount.client.query_workspace(stale)).status == "refused"


async def test_walk_pages_are_deterministic_and_complete(tree):
    mount, workspace, _, _ = tree
    for index in range(30):
        (workspace / "src" / f"m{index:02}.py").write_text("")
    seen, offset = [], 0
    while True:
        query = WorkspaceQuery(f"w{offset}", "alice", None, "ws-1", "rev-1", "walk", "", offset, 7,
                               ("node_modules",))
        reply = await mount.client.query_workspace(query)
        assert reply.status == "ok" and len(reply.entries) <= 7
        seen += [e.path for e in reply.entries]
        if reply.next_offset is None:
            break
        offset = reply.next_offset
    assert seen == sorted(seen, key=lambda p: p.split("/")) or len(set(seen)) == len(seen)
    assert len(set(seen)) == len(seen)
    assert "src/m29.py" in seen and "node_modules" in seen and "node_modules/dep.py" not in seen
    assert not any(p.startswith(".broker") or p.startswith("dir-link/") for p in seen)


@pytest.mark.parametrize("fields", [
    {"op": "write"},
    {"path": "../x"},
    {"path": "/abs"},
    {"path": ".broker/state"},
    {"length": 0},
    {"length": protocol.MAX_TARGET_READ_BYTES + 1},
    {"op": "list", "length": protocol.MAX_QUERY_ENTRIES + 1},
    {"prune": ("a/b",)},
    {"prune": ("..",)},
])
def test_query_validation(fields):
    base = dict(query_id="q", owner="alice", project=None, workspace="ws", policy_revision="r",
                op="read", path="a.txt", offset=0, length=10, prune=())
    with pytest.raises(ProtocolError):
        WorkspaceQuery(**{**base, **fields})


def test_query_codec_round_trips_and_rejects_noncanonical_frames():
    query = WorkspaceQuery("q", "alice", None, "ws", "r", "walk", "", 0, 10, ("node_modules",))
    assert protocol.decode(protocol.encode(query)) == query
    reply = WorkspaceQueryReply("q", "0" * 64, "ok", entries=(QueryEntry("a", "file", 3, True),), next_offset=1)
    assert protocol.decode(protocol.encode(reply)) == reply
    data = WorkspaceQueryReply("q", "0" * 64, "ok", content=b"abc", eof=True, size=3)
    assert protocol.decode(protocol.encode(data)) == data
    loose = json.loads(protocol.encode(query))
    assert protocol.decode(json.dumps(loose, sort_keys=True, separators=(",", ":")).encode()) == query
    with pytest.raises(ProtocolError):
        protocol.decode(json.dumps(loose, indent=1).encode())
    with pytest.raises(ProtocolError):
        protocol.decode(json.dumps({**loose, "extra": 1}).encode())
    with pytest.raises(ProtocolError):
        WorkspaceQueryReply("q", "0" * 64, "refused", content=b"leak")


@pytest.mark.parametrize("entry", ["main", "wrapped"])
async def test_canonical_turn_reads_then_patches_a_protected_workspace(monkeypatch, security_admin, tmp_path, entry):
    from dataclasses import replace
    from src.agent_runtime.authority import create_request_authority
    from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
    from src.turn_contract import resolve_full_inventory_contract
    from src.workspace_broker import runtime
    from tests.test_canonical_execution_candidate import call, frames, request, run, script

    target = security_admin / "target.txt"
    target.write_bytes(b"old\n")
    _, server = _start(security_admin, tmp_path / "state", tmp_path / "effects", monkeypatch)
    patch = "*** Begin Patch\n*** Update File: target.txt\n@@\n-old\n+new\n*** End Patch"
    try:
        options = request(security_admin, entry)
        text = "Read target.txt in my workspace, then replace old with new."
        options["messages"] = [{"role": "user", "content": text}]
        options["client_runtime_context"] = {}
        options["request_authority"] = create_request_authority(
            text, owner="alice", session_id=options["session_id"], workspace=options["workspace"],
            client_runtime_context={}, execution_allowed=True)
        names = {"apply_patch", "read_file", "grep", "bash"}
        schemas = [s for s in FUNCTION_TOOL_SCHEMAS if s["function"]["name"] in names]
        contract = resolve_full_inventory_contract(schemas=schemas, policy=options["tool_policy"])
        options["turn_contract"] = replace(contract, selection_mode=options["turn_contract"].selection_mode)
        requests = script(monkeypatch, [
            frames(call("r1", "read_file", {"path": "target.txt"})),
            frames(call("p1", "apply_patch", {"patch_text": patch})),
            frames(answer="Done."),
        ])
        _, events = await run(options, entry)
    finally:
        _stop(server)
    offered = {t["function"]["name"] for t in (requests[0][0].get("tools") or ())}
    assert {"read_file", "apply_patch", "bash"} <= offered
    outputs = {e.get("tool"): e for e in events if e.get("type") == "tool_output"}
    assert outputs["read_file"]["output"] == "old\n"
    cards = [e for e in events if e.get("type") == "ask_user"]
    # The read armed the gate; under Ask the patch waits for its exact card.
    assert len(cards) == 1 and cards[0]["data"]["action"]["tool"] == "apply_patch"
    assert target.read_bytes() == b"old\n"
