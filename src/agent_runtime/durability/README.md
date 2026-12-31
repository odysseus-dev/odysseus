# B2 dormant candidate, contract 1.0

Baseline and HEAD: `48c784b8829c123cc0ab3a15cbeb640981e071e2`, branch
`hv2/lane-a-durability`. Checkpoint-038's 91 overlay hashes matched before
edits. Checkpoint metadata SHA256:
`437403963046ba4c1cdee0e288293bbe43515e6a22c14b47fa63f329fb51ae54`.
B1 interface SHA256:
`cb583505d56bd955b7cb75315cd4bfbbf64ca1fdbc7ef72b951c159842f73183`.

This package is disabled by default. The held canonical cohort exercises it
through the invocation holder, dispatcher and provider in isolated fixtures.
Application bootstrap, production routes and scheduled workers do not enroll
this runtime. Started bodies have no restart continuation or effect replay.
D01-D08 remain unapproved deployment/activation recommendations. Explicit test
settings and the local ownership experiment do not settle those policies.

SQLite owns control facts. Existing JSONL v1 and typed `EffectHistory` reducers
own effect truth. A SQLite grant does not prove producer entry, and a closed
control projection does not mean semantic success or verified external state.

## APIs and caller obligations

Descriptions such as cursors, references and acknowledgments are frozen data.
Live tickets/permits are issuer-held objects checked by identity, process,
held domain proof, owner/session, attempt/generation and row revision. They
cannot be recovered from a UUID, lookup, copied dataclass or stored event.
Ingress must supply the actual authenticated sealed `RequestAuthority`; a Python
type check is not authentication. No credentials, raw authority or approvals
are serialized. Original prepared limits retain integer, negative, zero and
None distinctions.

```python
owner = LocalDomainOwnership.acquire(database_path, effects_directory, enabled=True)
store = ExecutionStore(
    connection_factory,  # exclusive sqlite3 DBAPI lease, e.g. engine.raw_connection
    settings=StorageSettings(journal_mode="WAL", synchronous="FULL", busy_timeout_ms=100),
    ownership=owner,
    session_binding=verify_persisted_owner_session,
    evidence=EffectEvidence(effects_directory),
    enabled=True,
)
store.initialize()  # explicit owned migration, never constructor recovery
admission = store.admit(actual_authority, submission_key, prepared_request)
```

Only `admission.created` with its live `ticket` can attach. Identical duplicates
return the same IDs without an attach/start capability. A changed owner-scoped
key meaning conflicts; session and original request digest are immutable.
Connections must have no caller transaction and belong to the held database.
On Python versions exposing `autocommit`, leases must use
`sqlite3.LEGACY_TRANSACTION_CONTROL`; both True and PEP 249 False are refused.
Legacy `isolation_level=None` and ordinary SQLAlchemy pooled leases remain
supported. The store ends transactions with explicit SQL COMMIT/ROLLBACK and
verifies that no transaction remains. Before returning an accepted lease, it
rolls back residual work, restores the captured transaction mode and isolation
level, and verifies both. An unverified lease is invalidated or its driver is
closed; cleanup failure poisons the writer and withholds acknowledgment while
preserving an existing callback or cancellation exception.
SQLAlchemy ORM Sessions/Connections are unsupported transaction owners here.
No transaction spans an external producer. SQLite settings are explicit and
effective values are verified on each lease. Synchronous bounded writes avoid
detached database workers; they can block the event loop for the busy bound.
This implementation makes no cancellation-latency or throughput claim.

| Operation | Signature/result | Failure and ownership |
| --- | --- | --- |
| Attach | `attach_attempt(cursor,ticket,invocation,*,contract_version='1.0') -> (cursor,AttemptAttachmentV1)` | Actual invocation authority by identity; existing initial journal/root; immutable association. Initial parented/nested invocations are unsupported. No journal or authority allocator. |
| Initial body | `grant_invocation_start(cursor,ticket,attachment) -> (cursor,permit)` | One attached-to-active CAS/event per attempt. Stored grant or reattachment cannot issue another permit. |
| Enter | `with store.enter(permit): ...` | Atomic identity check and consumption under the per-execution lock; register active cleanup until context exit. The actual consuming task must close its streams/children inside this context. |
| Prepare | `prepare_operation(cursor,ticket,attachment,OperationReservation) -> cursor` | Existing server journal/action ID is the logical step reference. Operation/binding digests and classification come from the trusted dispatcher, never a new normalizer or model input. |
| Dispatch | `grant_dispatch(cursor,ticket,attachment,reservation,*,claim=None,revalidate) -> (cursor,permit)` | Exact current resource/policy callback, one grant, required live synchronization receipt or explicit trusted read. Does not consume/restore approval. No independent producer is selected here. |
| Settle | `link_evidence(cursor,ticket,attachment,reservation,*,references=(),result_ref,read_receipt_ref=None,action_dispatch_id=None) -> cursor` | Requires acknowledged entry and dispatch cleanup exit. Links the exact granted claim's terminal outcome or an actual classified-read receipt. Cancellation still permits settlement. |
| Abandon | `abandon_grant(cursor,ticket,attachment,reservation,permit,*,reason_ref) -> cursor` | Requires the original acknowledged, unentered dispatch permit. Cancellation still permits abandonment. A clean rollback retains the permit. A successful commit retires it, and exact duplicate delivery with the original permit only returns the current cursor. Settling an abandoned operation raises `Conflict`. |
| Cancel | `cancel(cursor,ticket,*,reason_ref) -> cursor` | Closes new starts, preserves cleanup/save rights. No cancellation-is-quiescence inference. |
| Milestones | `milestone(cursor,ticket,kind,*,reference) -> cursor` | Separate producer_finished, stream_drained, cleanup_settled facts from actual owners. Active body membership prevents cleanup acknowledgment. |
| Save boundary | `save_in_transaction(cursor,ticket,*,result_key,payload_digest,write,verify) -> (cursor,ResultSaveAcknowledgmentV1)` | History-owner callbacks use the exact transaction. Same key/digest verifies the original row; changed/missing data conflicts. No cached result published before COMMIT. |
| Finalize | `finalize(cursor,ticket,attachment,*,decision,decision_ref,verify_result) -> cursor` | Requires actual CompletionDecision, producer/drain/cleanup/save facts, result availability and complete current effect integrity. Records the supplied semantics without upgrading them. Repeat is delivery/lookup only. |
| Restart reconciliation | `reconcile_interrupted_execution(authority, logical_execution_id) -> cursor` | Verifies control events and the original session incarnation. A nonterminal attempt must have a coherent departed-owner proof. Returns no start authority. |
| Pre-start resume | `resume_unstarted(authority, interrupted_cursor, prepared, *, request) -> Admission` | Explicit authenticated owner ingress supplies fresh authority and revalidates the original prepared input. The predecessor must be departed, uncancelled, and have no body-start grant, operation or save. Success allocates a new generation and requires a fresh journal/effect root. Duplicate delivery has no ticket. |
| Acknowledge | `acknowledge_interruption(authority, logical_execution_id, *, request, action_id, claim_ref) -> cursor` | Explicit authenticated owner ingress names the exact granted effect ID for an unresolved action after predecessor exit. The user event leaves the operation, witness, outcome and interruption intact. Exact duplicate delivery has no extra event. |

No later operation is admitted while a prior grant in the same invocation lacks
settlement. This sequential foundation cannot enroll concurrent tool batches.
Independent invocation bodies have no global mutex. The pre-start recovery
boundary uses the existing owned store and control event sequence. It preserves
all previous journal associations and grants. The new attempt uses the same
logical execution and prepared limits, and its one-use ticket exists only after
the allocation commit is acknowledged. A trusted HTTP caller must authenticate
the request, obtain explicit owner intent, seal current Gate08 authority and
validate input availability. Store recovery methods have no automatic caller.
Inventory can expose the exact acknowledgment alongside an unknown effect.
Cross-execution conflict domains, post-start transcripts and automatic-entrypoint
gates remain integration boundaries.

Transaction failures before COMMIT roll back. COMMIT errors or lost post-COMMIT
acknowledgments issue no ticket/permit/result acknowledgment and poison that
writer instance. Cancellation remains observable on both sides of COMMIT; it
does not imply rollback. Inspect the same key/event/result in a new read-only
view; never mint an alternate key or replay the body to resolve ambiguity.
The ledger and actual result row permit acknowledgment lookup. A duplicate
pre-start recovery request can locate its committed successor without
manufacturing a lost ticket.

### Trusted callback contract and fork behavior

`session_binding`, `revalidate`, `write`, `verify` and `verify_result` are
trusted in-process callbacks that run inside the store's single
`BEGIN IMMEDIATE` transaction. They may read and write through the supplied
connection. They must not commit, roll back, open or release savepoints,
execute `BEGIN`/`END`/`executescript` transaction control, await, start
producers or retain the connection. They must also avoid appending to or
synchronizing a log held by the evidence check. `transaction_guard.py` enforces
transaction ownership
without trusting the callback: a SQLite authorizer denies and records any
transaction-control statement while a callback runs, and a random sentinel
savepoint detects an ended or replaced transaction (including commit followed
by a new `BEGIN`, which `in_transaction` alone cannot see) even if a callback
removed the authorizer. The check runs immediately after every callback and
also rejects changes to `autocommit` or `isolation_level`, even when the
callback swallowed a denied mode setter's exception. It runs
again before COMMIT. A violation poisons the writer instance, raises
`OutcomeUnknown`, and no acknowledgment, ticket, permit or event is produced
for the violating operation. A prevented statement leaves the original
transaction intact and rolled back by the store. If a callback defeats the
authorizer and commits, that earlier commit cannot be undone; it is reported,
not acknowledged. These callbacks are trusted code, not sandboxed code.

### Durable source identities and context compaction

`ResultSaveAcknowledgmentV1.committed_ref` names the original message row.
Idempotent saves and finalization verify that same row, owner, session and
payload. The integration-owned durable adapter must require Lane D's
`nondestructive=True` compaction (or its trusted `preserve_raw_history` session
mode), including deferred plans and reapplication after restart. It must never
route durable history through legacy `replace_messages`, which deletes rows
and assigns fresh IDs. Derived projections may change context selection while
acknowledged raw message identities stay stable. This is an adapter gate, not a
new schema or an implemented runtime adapter.

Every public operation validates process ownership before touching any store
mutex (`_lock` preflight). A fork child inherits locks that vanished parent
threads may still hold, so it is rejected (`Conflict`) instead of blocking.
Transaction-time ownership checks remain, and no lock is replaced or released.

`lookup_result_ack(snapshot,authority,logical_execution_id,*,result_key,
payload_digest,verify_result)` resolves a lost save acknowledgment using the
same original key/digest and real row check. It returns only the committed
description, never an attach/start permission. Changed/deleted results refuse
lookup without reconstructing them.

## Evidence adapter

`EffectEvidence(directory).inspect(root_effect_log_id) -> DurableEffectView`
opens existing bytes read-only, with cooperative nonblocking shared flock. It
validates the entire current LF-terminated file into local staged objects before
publishing history or references. It reuses the existing typed codecs/history;
there is no second success reducer, EffectLog construction, `_LIVE` registration,
repair, truncation, interrupted-outcome append or remote call. Malformed JSON,
duplicate keys/positions/claims, unsupported versions, torn tails, missing files,
aliases and observed replacement fail explicitly. The bounded reader currently
requires qualified POSIX flock; other platforms fail closed.

`synchronize(root,ownership)` explicitly takes the cooperative exclusive lock,
revalidates exact bytes/name/inode, fsyncs that file and directory ancestry and
issues live adapter-time sync references. It attests synchronization now, never
the historical writer's fsync acknowledgment. A read reference or copied sync
description cannot satisfy a new grant's live acknowledgment check.

Grant, settlement and finalization parse and hash one root before acquiring
SQLite's writer lock. They check exact references against that view and hold
its shared descriptor lock through COMMIT. The journal takes an exclusive
lock for append and torn-tail repair. Descriptor and path checks detect
observed mutation before COMMIT and withhold acknowledgment if a change is
observed after COMMIT. A detached `verify_fence(token)` streams and hashes the
record and its entire prefix on every call. Its cost scales with prefix
length. The live barrier pays for strict parsing outside SQLite, plus
control-row and reference checks within SQLite. Use a protected local
persistence directory. The file locks coordinate participants that honor
flock and metadata guards can only report observed out-of-band writes.

Each reference contains root log, issuing journal/action/effect where present,
record kind/sequence, SHA256 of exact envelope bytes including LF, record end
byte boundary, SHA256 of the exact prefix through that record, format and sync
disposition. Observation v1 does not carry claim/effect IDs: those remain None;
actual source action/dispatch and observation IDs are retained. Correlation and
freshness stay with existing typed evidence owners; overlap never invents a
claim association. Root log identity is distinct from issuing journal identity.

## Migration contract

`initialize()` exclusively owns an explicit short SQLite transaction. Version 1
creates only `b2_executions`, `b2_attempts`, `b2_journals`, `b2_operations`,
`b2_events`, `b2_result_saves` and `b2_migrations`, plus immutable-journal and
append-only-event guards. No global user_version change, historical backfill,
session cascade or legacy-row transformation occurs. Defaults and uniqueness
constraints are in `migrations.DDL`. Migration `b2-control-v1` retains its
original DDL and checksum. Migration `b2-resource-keys-v2` adds the nullable
`b2_operations.resource_keys` column. Existing rows keep their original
values with NULL resource keys. DDL and ledger completion commit together.
Startup checks both ledger and actual table/trigger definitions; unknown,
partial or altered schemas refuse writer readiness. Repeat initialization does
not reset later state. Future schema edits require a new additive version after
this candidate is frozen. New schema is not registered in generic create_all.

Events allocate per-execution sequence and update row revision/state in the same
transaction. `reduce_control_events` can rebuild that control projection and
inventory compares it with materialized fields. This is not a model safe-point
snapshot and contains no next executable step. An old binary ignoring this
guard is not fenced by additive tables; old-writer exclusion is operational work.

## Real history owner and source seam

The additive `SessionManager.save_message_durable(store,cursor,ticket,message,*,
result_key)` uses the real chat_messages/sessions tables, the existing upload
reservation owner and persistable media representation. It invalidates cached
history and publishes `_db_id` only after acknowledged commit. Deleted/wrong-owner
sessions, missing uploads and unavailable reservation owners fail. Legacy
add_message/_persist_message are unchanged and are not durable acknowledgments.

`SessionManager.verify_durable_result(conn,ref,owner,session,digest,*,
verify_attachments=None)` checks exact real content/metadata at finalization or
inspection. Required attachments need an explicit pure availability checker from
their owner; none is fabricated. Later compaction/deletion can make a saved row
unavailable. No source reconstruction or new retention policy follows.

Execution ownership survives chat deletion. The live owner may still cancel,
link actual evidence and record cleanup, interruption or a blocked execution.
The history owner reports result availability from the real row. An unavailable
result raises `SavedResultUnavailable` at the store boundary and produces no
finalization acknowledgment. The completion consumer reports blocked or
interrupted after its cleanup obligations are handled.

`read_source_reference(conn,actual_authority,message_id) -> SourceReferenceV1`
joins actual chat_messages/sessions ownership and hashes owner/session/real ID,
role/content/full metadata. Legacy revision is explicitly None. Trust/provenance
changes invalidate the digest. Missing IDs never become list-index identities.
This is a bounded read seam for D, not raw-history revision/projection schema or
approval of the proposed B7 persistent schema.

## Inventory, ownership experiment and limitations

`read_only_database(path)` captures a stable rollback-format SQLite file/consistent
backup into private memory, checks integrity and enables query_only. It never
opens source SQLite sidecars. Existing WAL/SHM/journal files or WAL-format headers
return unavailable, even without a currently visible WAL. No immutable=1 bypass
or independent DB/WAL copy is used. `read_only_database(path, allow_wal=True)`
opens a pinned read-only SQLite snapshot. Both main-plus-WAL bytes and logical
page bytes must fit the backup budget for an in-memory copy. Larger snapshots
read directly through SQLite and may hold a WAL reader open until closed.
The live mode uses SQLite's normal shared-memory sidecar coordination.
`inventory(snapshot,authority,evidence,*,
verify_result=None)` is owner/session scoped, flags unfinished/granted-unknown,
unsettled/corrupt effects, projection disagreement and unavailable results, and
always reports resumable=False. Missing result checkers are labeled unchecked.
Legacy scheduler/background/mail inventory is not yet integrated.

`LocalDomainOwnership.acquire(...,enabled=False)` is an explicit POSIX local-domain
experiment, unused by app startup. It requires unaliased database paths and their
canonical sibling effects directory, non-followed single-link regular lock inode,
noninheritable descriptor and identity checks. There is no release-on-timeout or
ordinary close API. Descriptors remain retained until process exit. Fork children
close inherited descriptors without LOCK_UN and cannot use the parent proof;
exec does not inherit it. A protected lock path, early bootstrap before all writes,
alternative writer/configuration rejection, descendant quiescence and qualified
OS/storage semantics remain activation requirements. flock cannot protect against
a privileged/in-process writer replacing the lock path; no deployment isolation
claim is made.

No paid inference, provider/remote probes, application services, commits, staging,
GitHub mutations or integration transfer were performed. Process-kill tests are
fail-stop evidence, not power-loss/storage qualification or crash recovery.

Roadforge snapshot: 13.3 dormant implementation; 13.4 evidence-reference portion;
13.5 store-level barrier/fencing portion; 13.8 partial fault-validation evidence.
13.6/13.7 raw-source schema/compaction cutover, safe-point snapshots, live runtime
barriers and 13.9 independent acceptance remain incomplete. No task is eligible
to tick while 13.2/D01-D08 and integrated acceptance prerequisites are unresolved.
