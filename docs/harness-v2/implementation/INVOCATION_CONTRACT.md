# Canonical invocation contract v1.0

`INVOCATION_CONTRACT_VERSION` in `src/agent_runtime/invocation.py` is `1.0`. This refines checkpoint 036's initial scope. The target remains one semantic execution loop with specialized profiles and compatibility adapters; both existing coordinators remain present.

`ExecutionInvocation` references the existing `ActionJournal` and sealed authority active after ingress wrappers. `bind_invocation` binds this object and delegates journal/action isolation to `bind_journal`. The completion gate remains the single journal/effect/completion owner for main and wrapped compact.

## Explicit identities

Nominal identity types live in the existing `src/agent_runtime/identity.py`. They provide static naming distinctions over strings, not runtime validation, authentication or allocation.

| Meaning | Type and current projection | Owner |
| --- | --- | --- |
| Durable logical job across attempts | `LogicalExecutionId`; no current invocation property/value | Reserved for B2's actual durable admission owner |
| One durable execution attempt | `ExecutionAttemptId`; no current invocation property/value | Reserved for B2's actual attempt owner |
| Current journal invocation | `JournalInvocationId`; `invocation.journal_invocation_id` derives from `journal.run_id` | Existing completion/journal owner |
| Parent journal invocation reference | `JournalInvocationId | None`; `parent_journal_invocation_id` derives from `journal.parent_run_id` | Existing parent selection/teacher handoff; same namespace as the referenced journal |
| One action dispatch | `ActionDispatchId | None`; `ActionReceipt.dispatch_id` derives from legacy `execution_id` | Existing `mark_dispatch`, after required effect-claim handling |
| Detached UI stream run | `DetachedUIRunId`; maps existing `agent_runs._Run.run_id` | Existing detached transport owner |
| Stable intended schedule occurrence | `ScheduledOccurrenceId`; no allocator added | Future scheduler/admission association; not inferred from mutable next_run or TaskRun.id |

B1 exposes only the journal IDs it actually owns. The misleading `ExecutionInvocation.execution_id` and `parent_execution_id` properties from 036 are removed without aliases. They are never redefined to mean logical durable execution. This is an internal contract correction; existing external metrics retain `run_id` and `parent_run_id` with their original journal meanings. Receipt/effect `execution_id` fields retain their legacy dispatch meanings and serialized shapes.

Parent is a reference role in the journal namespace, not a seventh unrelated identifier namespace. No identity field is stored twice. Journal IDs, root EffectLog IDs, dispatch IDs, UI IDs, future logical executions and attempts must be associated explicitly, never inferred interchangeable because they contain UUIDs. See [B2_INVOCATION_INTERFACE_V1.md](B2_INVOCATION_INTERFACE_V1.md) for the durable mapping and attachment specification.

## Consumed main-to-compact inputs

After its existing selection and policy checks, main's compact branch reads the bound invocation's endpoint, model, `budget.max_tokens`, `budget.max_rounds` and `budget.max_tool_calls`. Completion captured these exact original arguments after applying the caller's defaults. Main does not mutate them before delegation. None, zero, negative and finite values pass through without reinterpretation. Main defaults remain 4096/20/0; direct compact defaults remain 768/8/0. Compact still applies its own existing clamps, reserves and native caps.

All other arguments continue through their existing path. In particular, main can route/narrow the TurnContract after scope creation, so the live routed contract is forwarded, rather than the initial selection stamp. Prepared context resolution is forwarded by reference. Context length, workload, fallback chains, headers, temperature, policy and authority mechanisms are not newly migrated. Authority remains inherited from active scope; there is no new explicit authority argument or root derivation in the handoff.

Both existing aclosing boundaries remain in the consuming task. Delegation creates no child invocation, journal or effect history. Missing invocation scope in this branch reports a broken wrapper invariant; it never constructs replacement authority or ownership. Unwrapped non-compact instrumentation retains its existing path. A test that intentionally unwraps compact must explicitly bind its invocation.

## Mandatory ownership and remaining seams

- Authority is the initial sealed ceiling by reference; current policy and active dispatcher authority still control every admission. Gate-only compatibility helpers may have authority=None, which grants nothing.
- Existing shared dispatch, exact one-use approvals, typed resources, required claims, effect observations and completion truth remain mandatory in their existing owners.
- Streaming stays SSE strings, with the same public metrics, decisions, error ordering and terminal delimiters. CompletionDecision remains the only completion decision; no additional success state exists on the invocation.
- Cancellation and cleanup remain owned by the consuming task and current nested owners. Scope restoration follows inner cleanup and completion presentation. No task, shielding or detached finalizer is added.
- Nested completion gates retain distinct journals, explicit-parent precedence and shared root effect lineage. Deferred teacher handoff still works after the parent gate closes.
- Direct compact retains its accepted separate completion/evidence behavior. Adding a new completion boundary requires an approved compatibility delta.

The moved fields are initial inputs to this specific compatibility branch. They are not an evolving fallback route or shared budget counter. Schema profile, selection stamp, workload and context-length fields remain descriptive. Future pre-delegation mutation must be characterized before using these fields as live state.

This contract does not implement B2 attachment/persistence, revocation, descriptors, raw-history migration, model admission, concurrent tools or engine convergence. The B2 interface is specified separately, with explicit entry gates. F1/F2/R1 regression fixtures remain controlling; cooperative fixtures do not establish real-socket or indefinitely cancellation-resistant behavior.

## Exact approval continuations

Interactive canonical approvals keep the paused turn's completion requirements and an ordered projection of dispatched action evidence on the pending, process-local approval record. A successful claim resumes in a new journal invocation and uses the same EffectLog lineage. The earlier invocation and dispatch IDs keep their original meaning. The approval store's existing ownership, expiry, retirement and single-use rules apply. Restart invalidates pending cards. Each resumed operation still passes current Gate08 policy and resource checks.

A model batch is dispatched in its own order. Gate08 alone decides whether an operation needs exact approval. At the first operation it answers with an approval card, the batch pauses: earlier operations keep their settled results, and later operations are not dispatched while the card is pending. The card's continuation records the batch's calls, the settled results and the deferred calls. It is presentation and evidence, never authority. After approval the approved operation runs, then each deferred call is validated against the current offer and dispatched in order through the ordinary dispatcher with no inherited grant. A deferred call that needs approval receives its own card and pauses the batch again. Denial, retirement, expiry, revocation and shutdown leave the deferred calls unexecuted. If the approved operation cannot complete, the deferred calls are not run and the answer says so.

An approved operation that fails is recoverable only when it is a confirmed no-effect failure: the dispatcher entered execution, neither the producer nor the receipt reports a mutation stage or uncertain effect, the EffectLog settled each of its claims as failed without a mutation stage, and every sealed filesystem target hashes identically before and after dispatch. The failure result then returns to the model with the rest of the batch, and the turn continues. The approval is spent. The identical operation is refused without a new card, and a corrected operation is a new proposal under current authorization and approval rules. Each logical turn recovers at most two such failures. Refusal before dispatch, policy refusal, partial or unknown outcomes, cancellation and failures without sealed filesystem targets keep the terminal report and are never retried.

A resumed request on the original provider route can replay the complete native batch with its original call IDs, provider metadata and one result for each call, in order. The server uses a separate execution receipt and tool-result context for textual calls and other routes. The receipt is about tool execution. An acknowledgment from an external producer leaves any remote state change unverified.
