# Harness V2 release scope

Harness V2 uses one execution engine for foreground agent turns and the compact client profiles. Profiles shape prompts and menus. The engine owns provider rounds, dispatch, recovery and terminal evidence. A failed provider, blocked call or uncertain mutation remains visible in the terminal result. Reported token totals, per-round estimates and measured provider costs have separate fields.

## Supported workflows

- Agent turns can continue through model fallback, retain the answering route for subsequent rounds and apply each candidate's context budget. History projection preserves stored conversation content. Fallback candidates share the admitted turn profile and tool contract.
- Document changes use the active editor revision. Mail reads and mutations use the selected account and message identity. Exact approvals authorize one reviewed operation. The engine can read saved skills and carry their output through subsequent rounds. Tool access comes from the authenticated request and server policy.
- Repeating an unchanged failed tool batch can trigger one answer-only round within the existing round limit. The answer can summarize evidence and incomplete work. Completion checks still require receipts for claimed effects.

## Execution policies

| Policy | Behavior |
| --- | --- |
| Plan | Read and propose. The server blocks mutations and command execution. |
| Ask | Default. The request supplies authority and sensitive or externally influenced calls may require exact approval. |
| Auto | The interactive chat owner grants scoped workspace authority. Native commands use a private network namespace. External observations keep the approval requirement for mutations. |
| YOLO | Routine personal data and selected workspace operations can continue across observations. Network access and reversible mail flags are opt-in. Destructive operations, commands, sending mail, executable task changes and sensitive operations require exact consent or stay blocked. |

Use the policy button beside the model picker in an existing chat. Choose YOLO, check the workspace, permissions and duration, then select Grant. Reopen the button to inspect the scope and expiry, change the grant, mark the task done or revoke it. New defaults include personal data and a selected, eligible workspace. Existing grants keep their original permissions. Revoke and issue a new grant to adopt the defaults. One grant can cover searching Notes and creating a checklist, updating a task name, creating a document and editing workspace files. Shared-note restrictions still apply. The task label is descriptive.

The per-chat policy control requires a signed-in owner. Auto defaults to two hours with a 12-hour maximum. YOLO defaults to one hour with a four-hour maximum. Both bind the owner, chat, workspace and project. Revocation, completion and expiry affect the next admission that depends on the grant. Scheduled work only carries independent authority. Operators can stop existing processes with the normal job controls. See the [threat model](../../THREAT_MODEL.md).

## Installation and experimental profiles

Use the repository's [installation guide](../../README.md) with Python 3.11 or later. Native Linux code execution requires functional bubblewrap containment. The default Docker image omits `bubblewrap` and runs under standard container namespace restrictions, so agent `bash` and `python` execution fails closed inside the default container while non-subprocess workflows remain available. `ODYSSEUS_HV2_ACTIVATE=1` enables the startup-owned SQLite persistence domain. Back up the application database before activation and keep the previous source and data snapshot for rollback. See the [deployment and upgrade contract](implementation/DEPLOYMENT_AND_UPGRADE.md).

Use the regular canonical application entry for release qualification. Keep `ODYSSEUS_HV2_NATIVE_HTTP=0` for that profile. Held-native HTTP has limited operation coverage. The protected workspace broker is a separate, trusted-launcher Linux profile for engineering trials. It provides bounded reads, broker-verified patches, restart reconciliation and disposable shell views. A separate `apply_patch` must commit a view's representable text edits. See the [broker guide](../workspace-broker.md) for root, format and writer limits.

The regular canonical entry offers native schemas from the live authorized catalog. Explicit tool selections and the current policy still constrain those schemas. Exact approval binds one operation, and its continuation can use the remaining authorized inspection tools to verify the result. A standard confined workspace accepts the Codex patch envelope with per-path checks and durable receipts. The protected broker requires its own verified commit. When a provider submits consecutive invalid tool batches, the canonical entry gives it a corrective retry and can settle with a final answer round without tools.

The pending approval deadline controls when the user can decide. A consumed compatibility approval remains confined to its single in-flight operation and live policy. Qualified approval bindings also check expiry at dispatch.

## Contributor extension points

- Add a tool through `src/tool_schemas.py`, declare its effects in `src/tool_capabilities.py` and bind its targets in the appropriate `src/agent_runtime` resource module. Verify the operation through canonical dispatch and its result or receipt.
- Change prompt and transport presentation under `src/agent_runtime/canonical_profiles.py` or `backend/agent`. Keep authorization and effect settlement in the canonical dispatcher and journal.
- To change provider behavior, exercise real stream parsing with a scripted transport. Check partial responses, fallback identity and cancellation through the public turn entry. The [retirement register](../legacy-retirement-register.csv) maps removed fixtures to the contracts they covered.
