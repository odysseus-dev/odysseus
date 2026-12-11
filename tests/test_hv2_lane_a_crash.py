"""Fail-stop subprocess evidence. These tests do not simulate power loss."""
import os
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from src.agent_runtime.authority import RequestAuthority
from src.agent_runtime.durability.evidence import EffectEvidence
from src.agent_runtime.durability.inspection import inventory, read_only_database


SCRIPT = r'''
import os,sqlite3,sys
from pathlib import Path
from types import SimpleNamespace
from src.agent_runtime.authority import RequestAuthority
from src.agent_runtime.effect_log import EffectLog
from src.agent_runtime.journal import ActionJournal
from src.agent_runtime.invocation import ExecutionInvocation
from src.agent_runtime.durability.ownership import LocalDomainOwnership
from src.agent_runtime.durability.evidence import EffectEvidence
from src.agent_runtime.durability.store import ExecutionStore,StorageSettings
from src.agent_evidence import CompletionDecision,CompletionStatus
from tests.test_hv2_lane_a_store import request,operation,claim,saved
from src.agent_runtime import effects as fx
root,stage=Path(sys.argv[1]),sys.argv[2]
path=root/'app.db';directory=root/'effects';directory.mkdir()
conn=sqlite3.connect(path,isolation_level=None)
conn.executescript("CREATE TABLE sessions(id TEXT PRIMARY KEY,owner TEXT); INSERT INTO sessions VALUES ('s1','owner'); CREATE TABLE messages(id TEXT PRIMARY KEY,session_id TEXT,owner TEXT,payload_digest TEXT);")
conn.close()
ownership=LocalDomainOwnership.acquire(path,directory,enabled=True)
factory=lambda:sqlite3.connect(path,isolation_level=None)
binding=lambda c,o,s:c.execute('SELECT 1 FROM sessions WHERE id=? AND owner=?',(s,o)).fetchone() is not None
evidence=EffectEvidence(directory)
store=ExecutionStore(factory,settings=StorageSettings('DELETE','FULL',100),ownership=ownership,session_binding=binding,evidence=evidence,enabled=True)
store.initialize()
authority=RequestAuthority.empty(owner='owner',session_id='s1')
def cut(name):
 if stage==name: os._exit(42)
admission=store.admit(authority,'submit1',request());cursor,ticket=admission.cursor,admission.ticket
cut('admit')
journal=ActionJournal(effects=EffectLog('a'*32,directory=directory))
cursor,attachment=store.attach_attempt(cursor,ticket,ExecutionInvocation(journal,authority))
cut('attach')
cursor,body=store.grant_invocation_start(cursor,ticket,attachment)
cut('body_grant')
with store.enter(body):
 reservation=operation(attachment)
 cursor=store.prepare_operation(cursor,ticket,attachment,reservation)
 cut('prepare')
 made=claim(SimpleNamespace(),journal,reservation)
 ref=evidence.synchronize(journal.effects.run_id,ownership).reference('claim',made.sequence)
 cut('claim')
 cursor,permit=store.grant_dispatch(cursor,ticket,attachment,reservation,claim=ref,revalidate=lambda _:True)
 cut('dispatch_grant')
 if stage.startswith('abandon_'):
  store.failpoint=lambda point: cut('abandon_'+point)
  store.abandon_grant(cursor,ticket,attachment,reservation,permit,reason_ref='cancel-before-entry')
 with store.enter(permit):
  with (root/'producer-ledger').open('ab') as stream:
   stream.write(b'producer-entered\n');stream.flush();os.fsync(stream.fileno())
  cut('producer')
  journal.effects.outcome(effect_id=made.effect_id,execution=fx.ExecutionOutcome.REPORTED_SUCCESS,impact=fx.Impact.POSSIBLE,execution_id=reservation.action_id + ":execution:1")
 refs=evidence.synchronize(journal.effects.run_id,ownership)
 cursor=store.link_evidence(cursor,ticket,attachment,reservation,references=[refs.reference('outcome',2)],result_ref='actual:result',action_dispatch_id=reservation.action_id + ":execution:1")
 cut('link')
for kind in ('producer_finished','stream_drained','cleanup_settled'):
 cursor=store.milestone(cursor,ticket,kind,reference='actual:'+kind)
cursor,ack,write,verify=saved(SimpleNamespace(store=store),cursor,ticket)
cut('save')
cursor=store.finalize(cursor,ticket,attachment,decision=CompletionDecision(CompletionStatus.UNVERIFIED,True,'canonical unverified'),decision_ref='decision1',verify_result=verify)
cut('finalize')
raise AssertionError('unknown cut')
'''


@pytest.mark.parametrize("stage", ["admit", "attach", "body_grant", "prepare", "claim",
                                   "dispatch_grant", "producer", "link", "save", "finalize"])
def test_process_death_inventory_is_repeatable_without_execution(tmp_path, stage):
    child = subprocess.run([sys.executable, "-c", SCRIPT, str(tmp_path), stage],
                           capture_output=True, timeout=20)
    assert child.returncode == 42, child.stderr.decode()
    ledger = tmp_path / "producer-ledger"
    entries = ledger.read_bytes() if ledger.exists() else b""
    assert entries.count(b"producer-entered") == (stage in {"producer", "link", "save", "finalize"})
    def files():
        return {str(p): (p.read_bytes(), p.stat().st_mtime_ns) for p in tmp_path.rglob("*") if p.is_file()}
    before = files()
    authority = RequestAuthority.empty(owner="owner", session_id="s1")
    for _ in range(2):
        with read_only_database(tmp_path / "app.db") as snapshot:
            report = inventory(snapshot, authority, EffectEvidence(tmp_path / "effects"))
            assert len(report) == 1 and report[0].generation == 1 and not report[0].resumable
            if stage in {"dispatch_grant", "producer"}:
                assert "granted_operation_outcome_unknown" in report[0].issues
            assert report[0].control_state == ("closed" if stage == "finalize" else
                                              "finalizing" if stage == "save" else
                                              "admitted" if stage == "admit" else
                                              "attached" if stage == "attach" else "active")
    assert files() == before
    conn = sqlite3.connect(tmp_path / "app.db")
    assert conn.execute("SELECT COUNT(*) FROM b2_attempts").fetchone() == (1,)
    assert conn.execute("SELECT COUNT(*) FROM b2_events WHERE kind='dispatch_granted'").fetchone()[0] <= 1
    conn.close()


@pytest.mark.parametrize("committed", [False, True])
def test_death_at_abandonment_commit_preserves_actual_durable_state(tmp_path, committed):
    stage = "abandon_after_commit" if committed else "abandon_before_commit"
    child = subprocess.run([sys.executable, "-c", SCRIPT, str(tmp_path), stage],
                           capture_output=True, timeout=20)
    assert child.returncode == 42, child.stderr.decode()
    assert not (tmp_path / "producer-ledger").exists()

    # SQLite opens the source normally after restart. Inspect a clean SQLite
    # backup because the source may still contain a leftover rollback sidecar.
    backup = tmp_path / "restart-backup.db"
    with closing(sqlite3.connect(tmp_path / "app.db")) as conn:
        assert conn.execute("SELECT COUNT(*) FROM b2_events WHERE kind='dispatch_abandoned'").fetchone() == (int(committed),)
        assert conn.execute("SELECT result_ref FROM b2_operations").fetchone() == (
            "abandoned:cancel-before-entry" if committed else None,)
        with closing(sqlite3.connect(backup)) as snapshot:
            conn.backup(snapshot)
    with read_only_database(backup) as conn:
        authority = RequestAuthority.empty(owner="owner", session_id="s1")
        view, = inventory(conn, authority, EffectEvidence(tmp_path / "effects"))
        assert ("granted_operation_outcome_unknown" in view.issues) is not committed
        assert not view.resumable
