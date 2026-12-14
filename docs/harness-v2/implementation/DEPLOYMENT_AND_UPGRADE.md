# Harness V2 deployment and upgrade contract

The regular agent entry uses the canonical engine by default. The startup-owned
persistence domain and held-native HTTP worker are separate development options.
Both are off by default. Enrollment selects a runtime path and grants no tool
permissions. Production activation of these options remains outside release scope.

## Controlled activation development bootstrap

The `ODYSSEUS_HV2_ACTIVATE=1` development switch is default off. It requires
`ODYSSEUS_CANONICAL_ENGINE_CANDIDATE=1`,
`ODYSSEUS_HELD_NATIVE_AUTHORITY_ENABLED=1`, `AUTH_ENABLED=true`,
`LOCALHOST_BYPASS=false`, and one process. `ODYSSEUS_DATA_DIR` and its
`effects/` child must exist before import, and `DATABASE_URL` must point to
their canonical `app.db` on a local POSIX filesystem. The import acquires the
executor lock and restore-parent fence before database migrations. The same
ownership object is passed to the lifespan native lifecycle. It remains held
until process exit, including after a startup failure or incomplete drain.

The regular `/api/chat_stream` agent entry uses canonical dispatch, including `get_workspace` and exact approval continuation. The startup-fixed `ODYSSEUS_HV2_NATIVE_HTTP=1` setting additionally selects the experimental held-native worker for direct agent form submissions with a limited field set. This worker supports plain text turns and durable `create_document`. It refuses `get_workspace` and exact approval continuation.

A previous binary that ignores the lock is not excluded by it. Stop that binary and all of its writers, preserve a consistent backup of the database and effects directory, and establish an exclusive upgrade window before running the development bootstrap. Merely turning the switch off does not qualify a binary downgrade.
Keep uncertain attempt and effect records for inspection; never replay an
ambiguous effect based only on a restart.

On a disposable database, an additive activation initialization preserved an
existing session and chat message, and the same binary could subsequently
import that database with the switch off without removing the `b2_*` tables.
This is a schema compatibility observation, not a rollback guarantee for
unsettled executions or older binaries. A qualified disablement procedure must
first drain active work, inspect unresolved attempts and effect journals, and
retain all uncertain evidence. Restoring a backup must use the existing
restore-parent exclusion fence and a consistent database plus effects copy.

## B4 persistence domain

Run all executors and recovery operations for a domain on one host with a shared
PID namespace, a local POSIX filesystem, and working POSIX advisory `flock`.
The database and its canonical sibling `effects/` directory must use stable,
unaliased paths. Keep `effects/.executor.lock` at the same device and inode for
the life of the domain and restrict out-of-band replacement of the database,
lock and restore-coordination directory. The owner holds the descriptor until
process exit. Duplication, PID reuse, a permission error and a replaced lock
can all prevent recovery. A successful lock acquisition alone cannot establish
that a predecessor exited.

Distinct PID namespaces, network filesystems, independent replicas and
multi-host executors are outside this contract. Back up and restore under the
existing SQLite backup procedure. Stop writers before replacing a database.

## Historical in-flight attempts

Before a future activation or upgrade from CP020, require a read-only preflight
for every persistence domain that contains historical attempts. CP020 active
attempts can lack the CP021 envelope proof needed even after an orderly process
exit. The admission check covers the domain and can refuse unrelated sessions
until ownership evidence is resolved.

1. Suspend new submissions and scheduled entry points in the existing deployment.
   Let current executions settle, or request cancellation through the original
   owner's normal path. Wait for the execution, its descendants and its stream
   cleanup to finish. A cancellation request alone leaves the outcome open.
2. Preserve a consistent SQLite backup plus the associated effect logs. Capture
   the device and inode of the original domain's `effects/.executor.lock` with
   `stat`. Use the original lock, since a copy has a different identity. Avoid
   copying the main database independently of a live WAL.
3. Inspect the standalone backup using the example below. Check both the control
   projection and the current attempt. The preflight reports structural
   incompatibility and leaves runtime liveness, session incarnation, the control
   event projection and effect availability to their existing checks.
4. Keep the domain dormant if the preflight reports rows, the lock identity is
   unknown, or an execution's effect remains uncertain. An authorized maintainer
   must reconcile against the recorded action, journal, native commit witness,
   external system state and existing result. Preserve the original execution,
   operation and result facts. An absent save acknowledgment is inconclusive.
   Reusing an idempotency key is an inspection mechanism where supported. Issuing
   an alternate submission key can repeat the effect.

Use the backup path and the original lock device and inode as arguments. The
existing inspection helper takes a private, query-only snapshot of a standalone
rollback-format database. An inspection error leaves the preflight unresolved.

```python
import json
import sys

from src.agent_runtime.durability.inspection import read_only_database

backup, device, inode = sys.argv[1:]
lock_identity = [int(device), int(inode)]
with read_only_database(backup) as db:
    rows = db.execute("""
        SELECT e.logical_execution_id, e.current_attempt_id, e.state,
               a.owner_proof_ref, a.executor_pid, a.request_envelope
        FROM b2_executions e LEFT JOIN b2_attempts a
          ON a.attempt_id = e.current_attempt_id
         AND a.logical_execution_id = e.logical_execution_id
         AND a.generation = e.generation
        WHERE e.state NOT IN ('closed', 'interrupted')
        ORDER BY e.logical_execution_id
    """).fetchall()

incompatible = False
for execution, attempt, state, proof, pid, encoded in rows:
    try:
        envelope = json.loads(encoded)
    except (TypeError, ValueError):
        envelope = None
    if (not isinstance(envelope, dict) or not proof or type(pid) is not int or pid <= 0
            or envelope.get('owner_proof_ref') != proof or envelope.get('executor_pid') != pid
            or envelope.get('owner_lock_identity') != lock_identity):
        incompatible = True
        print(execution, attempt, state, 'missing or inconsistent owner evidence')
sys.exit(1 if incompatible else 0)
```

The list includes `blocked` rows because admission checks them. Existing
reconciliation can record interruption for supported unclosed states only after
the store proves predecessor exit and verifies the persisted session and event
projection. Missing or inconsistent proof, a surviving or uncertain executor,
a replaced lock, unavailable session identity and invalid evidence need manual
investigation. A granted operation with unknown outcome has no automatic replay
or automatic successful finalization. Closed and interrupted attempts are excluded
from this structural scan. An interruption does not settle an unknown operation.

## Database compatibility

| Area | Qualified contract |
| --- | --- |
| SQLite application database | Fresh schema, additive upgrades, session identity, foreign key enforcement, FTS5 where installed, and file-based administration |
| PostgreSQL application database | Fresh SQLAlchemy schema, additive application upgrades and supported backfills, session CRUD and opaque incarnation, UTC server defaults, and transactional task-automation DDL |
| SQLite-only areas | B2 execution and evidence persistence, B4 local ownership, project-authority SQL and its existing-table upgrades, transcript FTS5, backup and restore with incarnation rotation, and the file-based legacy owner sweep and pre-`base_url` endpoint reset |

Serialize schema upgrades in one application process before starting workers.
PostgreSQL qualification covers additive upgrades over supported application
schemas. The pre-`base_url` endpoint reset is an old SQLite file migration.
Concurrent PostgreSQL schema initialization and arbitrary historical schemas
are outside the qualification. The SQLite scheduler's legacy table rebuild
remains for its original pre-automation schema. Use a consistent backup before
upgrading a customized legacy schema.

## Stream lifecycle

The chat bridge uses one producer task from the first pull through close. It
binds the route turn contract and bridge around the request authority, journal
and agent stream. A consumer may stop, cancel or hand off sequential pulls
across tasks. It never receives the producer's live invocation context. The
producer waits for the next pull and its owner is joined before close returns.
Direct internal streams retain same-task iteration and close. This preserves
the paused skill audit's ability to read the current journal and keeps prepared
durable invocations and their task-bound grants in their existing owner task.
