"""Isolated measurement primitives, imported by the offline pytest benchmark.

Run with scripts/hv2_validate.py and tests/test_hv2_integration_sqlite_contention.py
using -s. The HV2_CONTENTION_JSON line is the machine-readable result. These
microbenchmarks do not implement or accept a durable runtime adapter.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import os
from pathlib import Path
import platform
import sqlite3
import statistics
import subprocess
import threading
import time


def distribution(values):
    values = sorted(values)
    if not values:
        return {"n": 0}
    return {"n": len(values), "median_ms": statistics.median(values) * 1000,
            "p95_ms": values[min(len(values) - 1, int(len(values) * .95))] * 1000,
            "max_ms": max(values) * 1000}


class TimedConnection(sqlite3.Connection):
    """Observe completed explicit B2 commits and acquired write-lock intervals."""
    measurements = None
    lock_acquired = None

    def execute(self, sql, *args, **kwargs):
        start = time.perf_counter()
        try:
            result = super().execute(sql, *args, **kwargs)
        except BaseException:
            if sql == "BEGIN IMMEDIATE" and self.measurements is not None:
                self.measurements["failed_begin"].append(time.perf_counter() - start)
            raise
        end = time.perf_counter()
        if self.measurements is not None:
            if sql == "BEGIN IMMEDIATE":
                self.lock_acquired = end
                self.measurements["begin_wait"].append(end - start)
            elif sql == "COMMIT":
                self.measurements["commit"].append(end - start)
                if self.lock_acquired is not None:
                    self.measurements["write_lock"].append(end - self.lock_acquired)
                self.lock_acquired = None
            elif sql == "ROLLBACK":
                self.lock_acquired = None
        return result


def make_store(database, directory, *, timeout_ms=100):
    from src.agent_runtime.durability.evidence import EffectEvidence
    from src.agent_runtime.durability.ownership import LocalDomainOwnership
    from src.agent_runtime.durability.store import ExecutionStore, StorageSettings
    directory.mkdir(exist_ok=True)
    owner = LocalDomainOwnership.acquire(database, directory, enabled=True)
    timings = {name: [] for name in ("begin_wait", "failed_begin", "commit", "write_lock")}

    def factory():
        connection = sqlite3.connect(database, isolation_level=None,
                                     factory=TimedConnection, check_same_thread=False)
        connection.measurements = timings
        return connection

    def binding(connection, owner, session):
        return connection.execute("SELECT 1 FROM sessions WHERE id=? AND owner=?",
                                  (session, owner)).fetchone() is not None

    store = ExecutionStore(factory, settings=StorageSettings("WAL", "FULL", timeout_ms),
                           ownership=owner, session_binding=binding,
                           evidence=EffectEvidence(directory), enabled=True)
    store.initialize()
    return store, timings


@contextmanager
def count_fsync():
    from unittest.mock import patch
    import stat
    original = os.fsync
    observed = {"file": [], "directory": []}

    def timed(fd):
        kind = "directory" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file"
        start = time.perf_counter()
        try:
            return original(fd)
        finally:
            observed[kind].append(time.perf_counter() - start)

    with patch("os.fsync", timed):
        yield observed


async def lag_during(operation):
    samples = []
    stop = asyncio.Event()

    async def heartbeat():
        while not stop.is_set():
            start = time.perf_counter()
            await asyncio.sleep(.002)
            samples.append(max(0, time.perf_counter() - start - .002))

    task = asyncio.create_task(heartbeat())
    await asyncio.sleep(0)
    try:
        result = await operation()
    finally:
        stop.set()
        await task
    return result, distribution(samples)


async def contend(store, database, authority, key, *, hold_ms=None):
    """Real SQLAlchemy write versus real synchronous B2 admission on the loop.

    None means retain the lock until B2 returns, forcing the configured timeout.
    A finite hold uses a thread, so release cannot depend on the stalled loop.
    """
    from sqlalchemy import text
    from src.agent_runtime.durability.contracts import OutcomeUnknown, PreparedRequestV1
    acquired, release = threading.Event(), threading.Event()
    observations = {}
    errors = []

    def writer():
        try:
            with database.SessionLocal() as session:
                session.execute(text("UPDATE sessions SET name='locked' WHERE id='s1'"))
                start = time.perf_counter()
                acquired.set()
                if hold_ms is None:
                    if not release.wait(5):
                        raise TimeoutError("benchmark lock release missing")
                else:
                    time.sleep(hold_ms / 1000)
                session.commit()
                observations["legacy_lock_ms"] = (time.perf_counter() - start) * 1000
        except BaseException as exc:
            errors.append(exc)
            acquired.set()

    thread = threading.Thread(target=writer)
    thread.start()
    try:
        if not await asyncio.to_thread(acquired.wait, 5):
            raise TimeoutError("benchmark writer failed to acquire")
        if errors:
            raise errors[0]

        async def admission():
            start = time.perf_counter()
            try:
                result = store.admit(authority, key, PreparedRequestV1(key, '0' * 64, 'main'))
                observations.update(admitted=result.created, ticket=result.ticket is not None)
            except OutcomeUnknown:
                observations.update(admitted=False, ticket=False, outcome_unknown=True)
            finally:
                observations["admission_ms"] = (time.perf_counter() - start) * 1000
                release.set()

        _, lag = await lag_during(admission)
        observations.update(loop_lag=lag, poisoned=store.poisoned)
    finally:
        release.set()
        await asyncio.to_thread(thread.join, 5)
        if thread.is_alive():
            raise TimeoutError("benchmark writer failed to terminate")
    if errors:
        raise errors[0]
    return observations


def environment(path):
    info = os.statvfs(path)
    mount = subprocess.check_output(
        ['findmnt', '-T', str(path), '-n', '-o', 'TARGET,SOURCE,FSTYPE'], text=True).strip()
    return {"python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
            "platform": platform.platform(), "cpu_count": os.cpu_count(),
            "block_size": info.f_bsize, "mount": mount,
            "limits": ["temporary local filesystem, warm caches, synthetic payloads",
                       "no production data, live inference, power-loss or target-disk qualification",
                       "commit timing includes SQLite and filesystem, not isolated hardware fsync latency"]}


def pragma_values(connection):
    return {key: connection.execute("PRAGMA " + key).fetchone()[0]
            for key in ("journal_mode", "synchronous", "busy_timeout", "foreign_keys")}


def evidence_scaling(store, authority, *, history_sizes=(0, 100, 500, 2000)):
    """Real B2/JSONL microbenchmark. No provider or tool execution is asserted."""
    from src.agent_runtime import effects as fx
    from src.agent_runtime.durability.contracts import OperationReservation, PreparedRequestV1
    from src.agent_runtime.effect_log import EffectLog
    from src.agent_runtime.invocation import ExecutionInvocation
    from src.agent_runtime.journal import ActionJournal
    results = []
    for count in history_sizes:
        admitted = store.admit(authority, f"scale-{count}", PreparedRequestV1("scale", '0' * 64, 'main'))
        log = EffectLog(f"{count + 1:032x}", directory=store.evidence.directory)
        journal = ActionJournal(effects=log)
        cursor, attachment = store.attach_attempt(admitted.cursor, admitted.ticket,
                                                  ExecutionInvocation(journal, authority))
        cursor, permit = store.grant_invocation_start(cursor, admitted.ticket, attachment)
        with store.enter(permit):
            pass
        # Historical inert records are explicitly fixture evidence, not executed tools.
        for i in range(count):
            log.claim(effect_id=f"fixture-{i}", run_id=journal.run_id, action_id=f"fixture-{i}",
                      operation=fx.OperationRef("fixture", "", '0' * 64))
        action = journal.run_id + ':action:1'
        reservation = OperationReservation(journal.run_id, action, action, '1' * 64, '2' * 64, 'required_claim')
        cursor = store.prepare_operation(cursor, admitted.ticket, attachment, reservation)
        claim = log.claim(effect_id=action + ':effect', run_id=journal.run_id, action_id=action,
                          operation=fx.OperationRef("fixture", "", '0' * 64))
        with count_fsync() as syncs:
            start = time.perf_counter()
            view = store.evidence.synchronize(attachment.root_effect_log_id, store.ownership)
            sync_ms = (time.perf_counter() - start) * 1000
        reference = next(r for r in view.references if r.sequence == claim.sequence)
        measurements = store.factory()
        timings = measurements.measurements
        measurements.close()
        start = time.perf_counter()
        cursor, dispatch = store.grant_dispatch(cursor, admitted.ticket, attachment, reservation,
                                                claim=reference, revalidate=lambda _: True)
        grant_ms = (time.perf_counter() - start) * 1000
        grant_lock_ms = timings['write_lock'][-1] * 1000
        with store.enter(dispatch):
            pass  # control-permit microbenchmark, no producer
        # This is a counterfactual narrow write, not a replacement API. Evidence
        # identity/currentness across this gap still needs A's reviewed proof.
        short = store.factory()
        try:
            start = time.perf_counter()
            store.evidence.acknowledged(reference)
            validation_ms = (time.perf_counter() - start) * 1000
            short.execute('BEGIN IMMEDIATE')
            short.execute("UPDATE sessions SET name='prevalidated-microbenchmark' WHERE id='s1'")
            short.execute('COMMIT')
            shortened_lock_ms = timings['write_lock'][-1] * 1000
        finally:
            short.close()
        # Do not fabricate a positive effect outcome or finalize the fixture lineage.
        results.append({"historical_records": count, "jsonl_bytes": sum(
            p.stat().st_size for p in store.evidence.directory.glob(attachment.root_effect_log_id + '*')
            if p.is_file()), "synchronize_ms": sync_ms, "grant_ms": grant_ms,
            "actual_grant_lock_ms": grant_lock_ms, "outside_sql_validation_ms": validation_ms,
            "counterfactual_short_write_lock_ms": shortened_lock_ms,
            "syncs": {k: distribution(v) for k, v in syncs.items()}})
    return results


def main():
    """Use disk-backed private pytest data and the existing offline runner."""
    import argparse
    import json
    import sys
    import tempfile
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('label', help='Unique validation evidence label')
    parser.add_argument('--python', default=sys.executable)
    parser.add_argument('--disk-root', type=Path, default=root.parent,
                        help='Existing scratch parent on the filesystem to measure')
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='hv2-m0-benchmark-', dir=args.disk_root.resolve()) as private:
        command = [sys.executable, str(root / 'scripts/hv2_validate.py'),
                   '--python', args.python, args.label, '--', '-q', '-s', '--tb=short',
                   '--basetemp=' + str(Path(private) / 'pytest'),
                   'tests/test_hv2_integration_sqlite_contention.py']
        result = subprocess.run(command, cwd=root)
    if result.returncode:
        return result.returncode
    evidence = root / 'evidence/hv2-integration' / args.label
    lines = (evidence / 'pytest.log').read_text().splitlines()
    records = [json.loads(line.partition('=')[2]) for line in lines
               if line.startswith('HV2_CONTENTION_JSON=')]
    if len(records) != 1:
        raise RuntimeError('Expected one complete contention result')
    (evidence / 'contention.json').write_text(json.dumps(records[0], indent=2) + '\n')
    print('Measurement: ' + str(evidence / 'contention.json'))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
