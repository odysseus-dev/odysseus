"""Deterministic filesystem transaction checks for the SEC01 broker."""

import hashlib
import json
import os
import subprocess
import sys

import pytest

from src.workspace_broker.transactions import Mutation, RecoveryRequired, TransactionError, WorkspaceTransactions


def broker_dirs(tmp_path):
    workspace = tmp_path / "workspace"
    state = tmp_path / "state"
    workspace.mkdir(mode=0o700)
    state.mkdir(mode=0o700)
    for name in ("journal", "stage", "backup"):
        (state / name).mkdir(mode=0o700)
    return workspace, state


def open_broker(workspace, state):
    return WorkspaceTransactions(workspace, state, expected_broker_uid=os.geteuid(),
                                 expected_application_uid=os.geteuid() + 1)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def test_add_update_delete_and_multifile_commit(tmp_path):
    workspace, state = broker_dirs(tmp_path)
    (workspace / "change.txt").write_bytes(b"old")
    (workspace / "remove.txt").write_bytes(b"gone")
    tx = open_broker(workspace, state)
    result = tx.execute("multi", "a" * 64, (
        Mutation("new.txt", "add", None, b"new"),
        Mutation("change.txt", "update", sha(b"old"), b"updated"),
        Mutation("remove.txt", "delete", sha(b"gone"), None),
    ))
    assert result["phase"] == "verified_commit"
    assert (workspace / "new.txt").read_bytes() == b"new"
    assert (workspace / "change.txt").read_bytes() == b"updated"
    assert not (workspace / "remove.txt").exists()
    assert {item["path"] for item in result["post_state"]} == {"new.txt", "change.txt", "remove.txt"}
    tx.close()


def test_stale_hash_refuses_without_mutation(tmp_path):
    workspace, state = broker_dirs(tmp_path)
    (workspace / "item").write_bytes(b"current")
    tx = open_broker(workspace, state)
    result = tx.execute("stale", "b" * 64, (Mutation("item", "update", sha(b"stale"), b"replacement"),))
    assert result["phase"] == "refused_before_entry"
    assert result["mutation_attempted"] is False
    assert (workspace / "item").read_bytes() == b"current"
    assert tx.status("stale", "b" * 64) == result
    tx.close()


def test_failure_after_first_mutation_rolls_back_actual_poststate(tmp_path):
    workspace, state = broker_dirs(tmp_path)
    (workspace / "one").write_bytes(b"before")
    tx = open_broker(workspace, state)

    def fail_after_first(checkpoint):
        if checkpoint == "mutated:one":
            raise OSError("injected interruption")

    result = tx.execute("rollback", "c" * 64, (
        Mutation("one", "update", sha(b"before"), b"after"),
        Mutation("two", "add", None, b"new"),
    ), checkpoint=fail_after_first)
    assert result["phase"] == "verified_rollback"
    assert (workspace / "one").read_bytes() == b"before"
    assert not (workspace / "two").exists()
    tx.close()


def test_startup_recovers_prepared_record_before_readiness(tmp_path):
    workspace, state = broker_dirs(tmp_path)
    (workspace / "item").write_bytes(b"before")
    info = os.stat(workspace / "item")
    open_broker(workspace, state).close()  # provision the paired backing before the interrupted transaction
    record = {
        "operation_id": "recover",
        "operation_digest": "d" * 64,
        "phase": "prepared",
        "mutation_attempted": False,
        "entries": [{"path": "item", "kind": "update", "prior": [info.st_dev, info.st_ino, sha(b"before")],
                     "after_sha256": sha(b"after"), "stage": "recover-0", "backup": "recover-0"}],
    }
    (state / "journal" / "recover.json").write_text(json.dumps(record))
    recovered = open_broker(workspace, state)
    assert recovered.status("recover", "d" * 64)["phase"] == "refused_before_entry"
    assert (workspace / "item").read_bytes() == b"before"
    recovered.close()


def test_uncertain_partial_blocks_later_operations_and_preserves_actual_state(tmp_path, monkeypatch):
    workspace, state = broker_dirs(tmp_path)
    (workspace / "item").write_bytes(b"before")
    tx = open_broker(workspace, state)
    monkeypatch.setattr(tx, "_rollback", lambda record: (_ for _ in ()).throw(OSError("rollback unavailable")))

    result = tx.execute("uncertain", "e" * 64, (Mutation("item", "update", sha(b"before"), b"after"),),
                        checkpoint=lambda point: (_ for _ in ()).throw(OSError("fail")) if point == "mutated:item" else None)
    assert result["phase"] == "uncertain_partial"
    assert (workspace / "item").read_bytes() == b"after"
    assert (state / "backup" / "uncertain-0").read_bytes() == b"before"
    assert (state / "journal" / "uncertain.json").exists()
    with pytest.raises(RecoveryRequired):
        tx.execute("blocked", "f" * 64, (Mutation("next", "add", None, b"x"),))
    tx.close()


def test_linked_parent_cannot_redirect_add_outside_workspace(tmp_path):
    workspace, state = broker_dirs(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (workspace / "alias").symlink_to(outside, target_is_directory=True)
    tx = open_broker(workspace, state)
    result = tx.execute("linked", "6" * 64,
                        (Mutation("alias/escape", "add", None, b"bad"),))
    assert result["phase"] == "refused_before_entry"
    assert not (outside / "escape").exists()
    tx.close()


def test_nested_add_parent_is_entered_effect_and_rollback_removes_it(tmp_path):
    workspace, state = broker_dirs(tmp_path)
    tx = open_broker(workspace, state)

    def fail_after_publication(point):
        if point == "mutated:nested/leaf":
            raise OSError("synthetic cancellation")

    result = tx.execute("nested", "9" * 64,
                        (Mutation("nested/leaf", "add", None, b"content"),),
                        checkpoint=fail_after_publication)
    assert result["phase"] == "verified_rollback"
    assert result["mutation_attempted"] is True
    assert not (workspace / "nested").exists()
    tx.close()


def test_nested_add_preentry_failure_has_no_parent_effect(tmp_path):
    workspace, state = broker_dirs(tmp_path)
    tx = open_broker(workspace, state)
    result = tx.execute("preentry", "8" * 64,
                        (Mutation("nested/leaf", "add", None, b"content"),),
                        checkpoint=lambda point: (_ for _ in ()).throw(OSError("before entry"))
                        if point == "prepared" else None)
    assert result["phase"] == "refused_before_entry"
    assert result["mutation_attempted"] is False
    assert not (workspace / "nested").exists()
    tx.close()


def test_update_preserves_executable_mode(tmp_path):
    workspace, state = broker_dirs(tmp_path)
    target = workspace / "script"
    target.write_bytes(b"old")
    target.chmod(0o750)
    tx = open_broker(workspace, state)
    result = tx.execute("mode", "7" * 64,
                        (Mutation("script", "update", sha(b"old"), b"new"),))
    assert result["phase"] == "verified_commit"
    assert target.read_bytes() == b"new"
    assert os.stat(target).st_mode & 0o777 == 0o750
    tx.close()


def test_abrupt_exit_after_publication_recovers_before_readiness(tmp_path):
    workspace, state = broker_dirs(tmp_path)
    (workspace / "item").write_bytes(b"old")
    script = """
import os, sys
from pathlib import Path
from src.workspace_broker.transactions import Mutation, WorkspaceTransactions
workspace, state = map(Path, sys.argv[1:3])
tx = WorkspaceTransactions(workspace, state, expected_broker_uid=os.geteuid(),
                           expected_application_uid=os.geteuid() + 1)
tx.execute('abrupt', '5' * 64, (Mutation('item', 'update', sys.argv[3], b'new'),),
           checkpoint=lambda point: os._exit(91) if point == 'mutated:item' else None)
"""
    child = subprocess.run([sys.executable, "-c", script, str(workspace), str(state), sha(b"old")],
                           check=False, capture_output=True, text=True)
    assert child.returncode == 91, child.stderr
    tx = open_broker(workspace, state)
    assert tx.status("abrupt", "5" * 64)["phase"] == "verified_rollback"
    assert (workspace / "item").read_bytes() == b"old"
    assert not (state / "backup" / "abrupt-0").exists()
    tx.close()


def test_abrupt_exit_after_durable_commit_returns_same_witness(tmp_path):
    workspace, state = broker_dirs(tmp_path)
    (workspace / "item").write_bytes(b"old")
    script = """
import os, sys
from pathlib import Path
from src.workspace_broker.transactions import Mutation, WorkspaceTransactions
workspace, state = map(Path, sys.argv[1:3])
tx = WorkspaceTransactions(workspace, state, expected_broker_uid=os.geteuid(),
                           expected_application_uid=os.geteuid() + 1)
tx._cleanup = lambda entries: os._exit(92)
tx.execute('committed', '4' * 64, (Mutation('item', 'update', sys.argv[3], b'new'),))
"""
    child = subprocess.run([sys.executable, "-c", script, str(workspace), str(state), sha(b"old")],
                           check=False, capture_output=True, text=True)
    assert child.returncode == 92, child.stderr
    tx = open_broker(workspace, state)
    record = tx.status("committed", "4" * 64)
    assert record["phase"] == "verified_commit"
    assert record["post_state"] == [{"path": "item", "kind": "update", "sha256": sha(b"new")}]
    assert (workspace / "item").read_bytes() == b"new"
    assert not (state / "backup" / "committed-0").exists()
    tx.close()


def test_abrupt_exit_during_rollback_preserves_backup_for_restart(tmp_path):
    workspace, state = broker_dirs(tmp_path)
    (workspace / "item").write_bytes(b"old")
    script = """
import os, sys
from pathlib import Path
from src.workspace_broker.transactions import Mutation, WorkspaceTransactions
workspace, state = map(Path, sys.argv[1:3])
tx = WorkspaceTransactions(workspace, state, expected_broker_uid=os.geteuid(),
                           expected_application_uid=os.geteuid() + 1)
original = os.rename
def interrupted(source, target, *args, **kwargs):
    if source == 'rollback-crash-0' and target == 'item':
        os._exit(93)
    return original(source, target, *args, **kwargs)
os.rename = interrupted
tx.execute('rollback-crash', '3' * 64,
           (Mutation('item', 'update', sys.argv[3], b'new'),),
           checkpoint=lambda point: (_ for _ in ()).throw(OSError('force rollback'))
           if point == 'mutated:item' else None)
"""
    child = subprocess.run([sys.executable, "-c", script, str(workspace), str(state), sha(b"old")],
                           check=False, capture_output=True, text=True)
    assert child.returncode == 93, child.stderr
    assert (state / "backup" / "rollback-crash-0").read_bytes() == b"old"
    tx = open_broker(workspace, state)
    assert tx.status("rollback-crash", "3" * 64)["phase"] == "verified_rollback"
    assert (workspace / "item").read_bytes() == b"old"
    tx.close()



def test_recovery_refuses_mismatched_store_and_concurrent_workspace_writer(tmp_path):
    from src.workspace_broker.storage import StorageBindingError
    for name in ('one', 'two'):
        (tmp_path / name).mkdir()
    root, state = broker_dirs(tmp_path / 'one')
    other_root, other_state = broker_dirs(tmp_path / 'two')
    broker = open_broker(root, state)
    try:
        with pytest.raises(BlockingIOError):
            open_broker(root, other_state)
    finally:
        broker.close()
    other = open_broker(other_root, other_state)
    other.close()
    for wrong_root, wrong_state in ((root, other_state), (other_root, state)):
        with pytest.raises(StorageBindingError):
            open_broker(wrong_root, wrong_state)
    open_broker(root, state).close()
    open_broker(other_root, other_state).close()


@pytest.mark.parametrize("layout", ["repository", "worktree"])
def test_separate_git_metadata_refused_before_patch_entry(tmp_path, layout):
    workspace, state = broker_dirs(tmp_path)
    separate = workspace / "metadata"
    separate.mkdir()
    (workspace / ".git").write_text("gitdir: metadata\n")
    (separate / "HEAD").write_text("ref: refs/heads/main")
    if layout == "repository":
        (separate / "objects").mkdir()
        (separate / "refs").mkdir()
    else:
        (separate / "commondir").write_text("../main")
        (separate / "gitdir").write_text("../.git")
    tx = open_broker(workspace, state)
    try:
        result = tx.execute("metadata", "b" * 64, (
            Mutation("Makefile", "add", None, b"all:"),
            Mutation("metadata/hooks/test", "add", None, b"test"),
        ))
        assert result["phase"] == "refused_before_entry"
        assert not result["mutation_attempted"]
        assert not (workspace / "Makefile").exists()
        assert not (separate / "hooks").exists()
    finally:
        tx.close()
