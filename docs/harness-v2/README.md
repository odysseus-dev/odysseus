# Odysseus Harness V2 Architecture and Consolidation Guide

See the [release scope](RELEASE.md) for current behavior and supported profiles. This guide retains the architecture and consolidation record.

The explicit `ODYSSEUS_HV2_ACTIVATE=1` development configuration now acquires
the executor domain before application database import migrations and starts
the native lifecycle in FastAPI lifespan. Authenticated agent requests without
an exact approval enter the canonical engine through `/api/chat_stream`.
`ODYSSEUS_HV2_NATIVE_HTTP=1` additionally serves the bounded direct agent
request cohort on native caller-loop workers. This development configuration
is not approved for production activation.

## 1. Current Harness V2 Architecture

Harness V2 uses one canonical execution engine. The main and compact entry points adapt callers to that engine. Explicit activation acquires the owned persistence domain, and the additional native HTTP setting serves a bounded cohort through the held worker path (see Section 5).

Execution boundary pipeline:

```text
Provider response
  -> Provider validation (src/llm_core.py, src/agent_runtime/provider_stream.py)
  -> Canonical execution (src/agent_runtime/canonical_engine.py, canonical_provider.py, canonical_profiles.py)
  -> Tool proposal and routing (backend/agent/*)
  -> Authorization and policy fence (src/tool_execution.py, src/agent_runtime/authority.py, tool_policy_authority.py)
  -> Resource arbitration and lifecycle (src/agent_runtime/invocation_holder.py, native_lifecycle.py, native_serving.py, resource_arbitration.py)
  -> Tool execution (src/agent_runtime/document_creation.py, src/agent_tools/*)
  -> Durable settlement and evidence (src/agent_runtime/durability/store.py, evidence.py, journal.py)
  -> Recovery or completion (src/agent_runtime/completion.py, durability/inspection.py)
```

Core tracked reference contracts in this branch:
- [INVOCATION_CONTRACT.md](implementation/INVOCATION_CONTRACT.md)
- [DEPLOYMENT_AND_UPGRADE.md](implementation/DEPLOYMENT_AND_UPGRADE.md)

## 2. Completed and Integrated Components

All components below are integrated and independently accepted within their declared offline qualification scope. The cross-component corrections listed last await independent remediation acceptance.

| Component | Key Modules | Status |
| --- | --- | --- |
| **CP023 / Gate08 Foundation** | `src/agent_runtime/authority.py`, `src/tool_execution.py`, `src/tool_approvals.py`, `src/agent_runtime/durability/*`, `src/agent_runtime/canonical_*.py` | Integrated and accepted (dormant) |
| **B4 Recovery & B5 Admission** | `src/agent_runtime/durability/inspection.py`, `src/agent_runtime/invocation_holder.py` | Integrated and accepted |
| **B6 Capability Registry** | `src/agent_runtime/capability_descriptor.py`, `src/agent_runtime/capability_registry.py`, `src/mcp_manager.py` | Integrated and accepted (dormant; plugin enrollment disabled) |
| **B7 Context & Evolving Memory** | `src/context_compactor.py`, `src/context_projection.py`, `src/evolving_memory.py`, `src/evolving_memory_provider.py` | Integrated and accepted (dormant; learning off) |
| **Wave 2 D13 Source Resolution** | `src/agent_runtime/durability/sources.py`, `src/agent_runtime/project_authority.py` | Integrated and accepted |
| **Wave 3 Native Durable Fence & Coding Read** | `src/agent_runtime/document_creation.py`, `src/agent_tools/coding_tools.py` (F-04 TOCTOU/descriptor confinement) | Integrated and accepted |
| **B5-L Cross-Loop Native Arbitration** | `src/agent_runtime/invocation_holder.py`, `src/agent_runtime/tool_task.py` (Option A original-owner bridge) | Integrated and accepted (offline cross-loop) |
| **F-01 Authoritative Held-Native Policy** | `src/agent_runtime/tool_policy_authority.py`, `core/database.py`, `src/settings.py`, `src/tool_execution.py` | Integrated and accepted (default-off) |
| **F-02 Native Arbitration Lifespan** | `app.py`, `src/agent_runtime/native_lifecycle.py`, `src/shutdown.py` | Integrated and accepted (default-off) |
| **Wave 4 Provider Protocol Correctness** | `src/llm_core.py` (`_SSEStreamReader`, `StreamCompletion`), `src/agent_loop.py`, `src/agent_runtime/canonical_provider.py`, `canonical_engine.py` | Integrated at `73a6bf392` via merge `38bccd022`; accepted for local integration |
| **B5-L-S Bounded Caller-Loop Serving** | `src/agent_runtime/native_serving.py`, `src/agent_runtime/native_lifecycle.py` | Integrated at `18c26c953`; accepted for dormant/offline scope only |
| **Cross-component corrections F-1 to F-4** | `src/llm_core.py`, `src/agent_runtime/native_serving.py`, `native_lifecycle.py`, `durability/ownership.py` | F-2, F-3, F-4 accepted; R-1/R-2/R-3 transport & admission fixes ready for targeted re-acceptance |

## 3. Security and Durability Contracts

1. **Sole Authorization Gate (Gate08)**: `src/tool_execution.py:execute_tool_block` is the single authoritative dispatch gate enforcing `RequestAuthority`, exact one-use approvals, capability ceilings, and F-01 SQLite policy revocation fences. Capability catalogs and context projections never grant execution authority.
2. **Atomic Revocation Fencing (F-01)**: When `ODYSSEUS_HELD_NATIVE_AUTHORITY_ENABLED` is enabled, `disabled_tools` policy state is stored in SQLite (`ToolPolicyState`) and enforced atomically across connections and processes. Admin-first revocation fences stale held writers with zero side effects; unqualified exact approvals inside held execution route to `refuse_unqualified_dispatch()` without consuming the approval ticket.
3. **Coding Read Confinement (F-04)**: Native `read_file` closes TOCTOU double-open races and fails closed on missing or unreadable descriptor inspection facilities.
4. **Durability and Domain Exclusivity (B2 / F-02)**: `ExecutionStore` uses SQLite WAL/FULL with foreign keys and `BEGIN IMMEDIATE` write transactions. JSONL v1 effect logs enforce claim-before-effect ordering. `LocalDomainOwnership` acquires an exclusive POSIX `flock` on `effects/.executor.lock` plus a shared restore fence. Both descriptors are held until the kernel tears the process down: there is no atexit release, because atexit handlers run while daemon caller-loop workers can still commit (finding F-2). Writers also re-check ownership inside their transaction (`document_creation.py`, Store transactions). SQLite write serialization is not treated as executor ownership.
5. **Dormancy Guarantee**: Default startup leaves `durability`, `native_lifecycle`, `tool_policy_authority`, `capability_*`, `evolving_memory`, and `canonical_engine` unloaded, creates zero `b2_*` or policy tables, starts no caller-loop workers, and acquires no executor lock. The explicit development configuration acquires the existing process-lifetime lock during `core.database` import, before its schema migrations and later application import writes. The effects directory and data directory must already exist. This lock excludes cooperating V2 processes only; older binaries that do not take the lock require an operator-enforced exclusive upgrade window.

## 4. Provider Execution Contracts

- **Completion policy by owner** (`StreamCompletion` in `src/llm_core.py`):
  - `TEXT_COMPATIBILITY` (tools-free chat, direct answers) may display text at a bare EOF and never releases actions.
  - `LEGACY_AGENT` (legacy effectful loop) withholds tool blocks unless termination is confirmed.
  - `STRICT` (canonical main, wrapped, direct, and held D13) requires a complete `[DONE]` or a confirmed successful finish. Tool calls are emitted only after the post-`[DONE]` drain reaches EOF, and the canonical engine awaits the owned provider result and transport exit before Gate08 or dispatch.
- **SSE framing**: `_SSEStreamReader` builds complete events from raw bytes (CR, LF and CRLF; strict per-line UTF-8; raw byte, frame, event-line and trailer bounds charged before retention; absolute monotonic deadlines). Strict and legacy-agent readers reject unknown fields, bare field lines and foreign event types. The `TEXT_COMPATIBILITY` reader follows the SSE specification: it ignores unknown fields, treats a bare field as empty, dispatches no empty data buffer, and skips foreign event types in the OpenAI-compatible branch. Ignored lines are still charged against every bound (finding F-4).
- **Post-DONE settlement**: strict owners require response EOF within an absolute 1.5 s window after `[DONE]` (`_OPENAI_TRAILER_DRAIN_TIMEOUT_S`). Closure within the window succeeds; later closure fails closed as `Incomplete provider stream` (502, not retried). The window length is a compatibility setting, not the safety mechanism. Display-only compatibility retains its 50 ms drain. The strict limit accommodates observed clean hosted EOF 605 ms after DONE (see `PROVIDER_SETTLEMENT_POLICY.md` in the remediation evidence).
- **Unreadable tool calls**: a tool call is unreadable when `_native_stream_calls_valid` refuses it: no name, no ID or a repeated one, or arguments that are not one JSON object. By default that is an `Incomplete provider stream`. The canonical engine asks the OpenAI-compatible and Anthropic readers to report it instead (`_report_unreadable_calls`; never for hook or held D13 runs). When the generation finished successfully, the round then ends normally with an empty batch, the engine refuses it and the model can try again. No call of that round is released.
- **Provider transport ownership**: an `httpx.AsyncClient` and its pooled connections are used only on the event loop that owns them. The primary client belongs to the first loop that needs one. Every other live loop gets its own client. A worker cancels and settles remaining tasks and default executor work before its loop-owned client finalizer runs. The application closes its own loop client after runtime drain succeeds. An incomplete drain does not report successful transport cleanup. Abrupt loop termination cannot explicitly close that loop's client from another loop. The local model gate (one generation per local origin) is process-wide and loop-agnostic; retired gates reject resumed waiters, which register against the current gate. Common loopback spellings at one scheme and port share a gate, while DNS aliases and multiple listener ports require an operator-chosen canonical URL.
- `OwnedProviderRound` is a `ToolTask` subclass that delivers synchronous `RoundExitV1` receipts including both delivered exceptions and undelivered `cleanup_error`.

## 5. Active Feature Flags and Enrollment Controls

| Flag / Control | Default | Effect |
| --- | --- | --- |
| `ODYSSEUS_CANONICAL_ENGINE_CANDIDATE` | Unset / `false` | Required for the activated development profile. The regular application entry uses the canonical engine with activation off as well. |
| `ODYSSEUS_HELD_NATIVE_AUTHORITY_ENABLED` | Unset / `false` | Enables F-01 SQLite authoritative `ToolPolicyState` initialization and lookup. |
| `ODYSSEUS_HV2_ACTIVATE` | Unset / `false` | Acquires startup ownership and configures the F-02 lifecycle. It requires the canonical flag, authoritative policy, authentication and a single process. |
| `ODYSSEUS_HV2_NATIVE_HTTP` | Unset / `false` | Requires Harness V2 activation. Serves the direct form agent cohort without additional request fields on a native worker. Other supported requests continue through the canonical application entry. |

The regular canonical application entry supports `get_workspace` and exact approval continuation. The experimental held-native HTTP cohort supports plain text and durable `create_document`. Held-native `get_workspace` returns `durable_dispatch_unavailable`, and held-native exact approval continuation is refused.

## 6. Supported Runtime Topology

- **Process model**: Strictly single-process per SQLite database domain (`--workers 1`). Starting a second process against the same domain fails closed with `Conflict` on `effects/.executor.lock` until the first process has been torn down.
- **Process lifecycle**: The domain lock is held for the lifetime of the process. Restarting native arbitration requires full process replacement rather than in-process lifespan cycling.
- **Serving**: when configured, B5-L-S runs each held native turn on one of a fixed set of daemon caller-loop worker threads (default one per grantable lease), with bounded admission, bounded per-turn event buffering, a delivery-stall timeout, and the arbiter on the ASGI loop. Turns start with an empty `contextvars.Context`, so request data, authority and canonical enrollment must be established inside the turn.
- **Cancellation semantics**: a consumer disconnect requests cancellation of the turn's owner task; worker capacity is released only when that task has actually finished. A synchronous writer that is already inside SQLite commits with its witness and the stream reports cancelled (503), never success. A turn cancelled before its first step records exactly one cancelled outcome (finding F-3).
- **Shutdown**: F-02 closes admission, cancels owners and served turns, and drains for up to 10 s. On an incomplete drain the binding is retained and a worker still inside uninterruptible code survives as a daemon thread. It dies with the process, which is crash-equivalent: the domain stays locked until teardown and uncertain operations are retained for recovery, never replayed.

## 7. Remaining Architectural Work

1. **Independent remediation acceptance (P0)**: Review F-1 to F-4, the test-isolation correction and the combined-runtime qualification on this branch.
2. **Production activation (P0)**: A configuration source for `NativeArbitrationConfig`, a reviewed held-native ingress that calls `lifecycle.stream` and enrolls inside the turn, the matching dormancy-guard change, `--workers 1` enforcement, and migration/rollback tests.
3. **Live provider qualification (P1)**: Measure the `[DONE]`-to-EOF tail and SSE dialect of supported endpoints before deciding the settlement window and strict-mode tolerance.
4. **Legacy Loop Retirement & Convergence (P2)**: The main loop is now a compatibility entry point and the preview coordinator has been removed. Keep provider and entry point parity under regression tests.
5. **Durable Plugin Revocation & Memory Governance (P2/P3)**: Persistent `CapabilityRegistry` tombstones (`C-W1`), `C-N1` manifest control-character rejection, and D6/D-E3 memory retention/orphan cleanup policies.

## 8. Historical Evidence

Development checkpoints, lane audits and qualification evidence are retained by the maintainers outside this source tree.

### Named manager actions and post-turn inference

A trusted request can name an existing management tool and ask for a supported safe write. The capability resolver binds that action and the tool's read actions in the existing request grant. Provider action enums reflect that grant. Account privileges, policy, backend identity, exact approval and resource binding still apply at dispatch. Contributors adding a manager action should update the shared action inventory and test its advertised schema and executed outcome under both writable and read-only grants.

An approval pause saves the response and preserves accounting without scheduling title or extraction inference. Optional title, memory and skill work starts only after the observed foreground stream goes idle. Jobs that run out of time waiting for idle are dropped. The application shutdown owner cancels and joins queued or active chat utility jobs with the existing runtime drain. Tests for new post-turn inference should cover successful foreground settlement, cancellation and pending approval.

When the trusted interactive request leaves a memory or notes write unresolved, the canonical catalog can offer eligible non-destructive actions for exact approval. An action offer supplies no execution grant. Gate08 binds the proposed arguments to the live native backend and the owner's collection or record before showing the approval card. A consumed approval authorizes that operation once. Inherited requests, delegated tokens, plan mode, disabled tools and exact reads cannot use this fallback. Managers without equivalent record binding continue to use their existing contracts.

An exact memory read requires read or search intent. Resource descriptions such as “saved” do not select an action. A compound request can use ordinary tool rounds, while a sealed list or search stays restricted to that operation.

## Interactive completion

The completion gate checks document revisions, note revisions and saved memory state in the issuing owner's store. Only an acknowledged local producer commit can supply the resource identity and action for that check. Each commit becomes a server-owned receipt that records family, owner, session, project, operation, record, revision and settlement. A receipt from another session or project, or a revision that is no longer current, confirms nothing. A claim about one named resource requires a matching identity and operation. One receipt cannot attest another identity in the same claim. A creation or update statement that names no identity is treated as an acknowledgement. When every attempted side effect of the turn succeeded and was confirmed, the gate reports the confirmed operations from application receipts. For a single commit, a compatible one-word acknowledgement may accompany the receipt when the turn can complete. A statement about a different family, action or identity, a file, or a turn with failed or uncertain effects keeps the unsupported-claim report. Other text, including text in other languages, is left unchanged. Workspace results use virtual labels when a workspace is attached, and the canonical provider prompt names an attached workspace at `/workspace` when its discovery tool is offered and its root is current.

A successful initial file inspection does not add a verification requirement to an edit. It cannot verify the result either. Required checks, failed validation and superseded post-edit readbacks still affect completion. A readback summary requires current reads covering every declared file.

Ordinary canonical turns can propose an unclassified document creation through exact approval when the current request permits proposal handling. The same owner, policy and resource checks apply to approval and execution. Explicit read-only and exact-read controls retain their restrictions.

Provider reasoning stays in the reasoning channel. A settled model round with no visible answer yields an explicit incomplete-response notice, with committed resource facts when available. Tool-call-only rounds may continue. Truncation and transport failure follow the existing failed-round settlement path.
