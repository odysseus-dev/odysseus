"""Run-owned action history. Model text cannot insert authoritative receipts."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field, asdict
from functools import wraps
from inspect import signature
import json
import logging
from typing import Any
from uuid import uuid4

from src.owner_identity import is_local_operator

from .identity import ActionDispatchId, artifact_identity, artifact_version, artifact_write_stamp, digest


@dataclass(frozen=True)
class ResourceCommit:
    resource: str
    owner: str
    record_id: str
    revision: str
    label: str
    action: str
    # Stamped from the dispatching request when the commit is attached.
    session_id: str = ''
    project_id: str | None = None
    # The requesting account. It differs from `owner` when a collaborator
    # writes a resource that another account owns and shares with them.
    actor: str = ''


@dataclass
class ActionReceipt:
    action_id: str
    call_id: str
    proposed_tool: str
    proposed_arguments: str
    provider_arguments: Any = None
    provider_tool: str = ''
    tool: str = ""
    arguments: str = ""
    transitions: list[dict[str, Any]] = field(default_factory=list)
    execution_id: str | None = None
    execution_path: str | None = None
    operation_started: bool = False
    outcome: dict[str, Any] | None = None
    artifact_versions: dict[str, str] = field(default_factory=dict)
    artifact_changes: list[str] | None = None
    _local_patch_checked: bool = field(default=False, init=False, repr=False)

    @property
    def dispatch_id(self) -> ActionDispatchId | None:
        """Typed meaning of the legacy execution_id field; no new wire key."""
        return ActionDispatchId(self.execution_id) if self.execution_id is not None else None

    @property
    def execution_attempted(self) -> bool:
        return bool(self.execution_id and any(
            step['stage'] == 'dispatched' and step.get('execution_id') == self.execution_id
            for step in self.transitions
        ))

    @property
    def operation_succeeded(self) -> bool:
        return bool(self.execution_attempted and self.outcome and self.outcome['success'])

    @property
    def dispatch_classified(self) -> bool:
        """Whether the entered dispatch has its single settlement classification."""
        return hasattr(self, '_dispatch_result')

    @property
    def patch_mutation_attempted(self) -> bool:
        return any(step['stage'] == 'patch_mutation_attempted' for step in self.transitions)

    @property
    def patch_rollback(self) -> str | None:
        return next((step['disposition'] for step in reversed(self.transitions)
                     if step['stage'] == 'patch_rollback'), None)

    def broker_outcome(self):
        if self.tool != 'apply_patch' or not self.execution_attempted or not hasattr(self, '_broker_outcome'):
            return None
        from src.workspace_broker.authority import broker_outcome

        return broker_outcome(self)

    def transition(self, stage: str, **details: Any) -> None:
        self.transitions.append({'sequence': len(self.transitions), 'stage': stage, **details})

    def normalize(self, block: Any, reason: str) -> None:
        tool, arguments = str(block.tool_type), str(block.content)
        if tool != self.tool or arguments != self.arguments or not any(t['stage'] == 'normalized' for t in self.transitions):
            self.transition('normalized', reason=reason, tool=tool, arguments=arguments,
                            previous_sha256=digest((self.tool, self.arguments)))
            self.tool, self.arguments = tool, arguments

    def finish(self, result: dict[str, Any]) -> None:
        if self.outcome is not None:
            return
        code = result.get('exit_code')
        valid_code = isinstance(code, int) and not isinstance(code, bool)
        approval_pending = bool(result.get('approval_required'))
        denied = bool(not approval_pending and (result.get('blocked')
                      or str(result.get('failure_kind', '')).endswith('_denied')))
        attempted = self.execution_attempted
        classification = getattr(self, '_dispatch_result', None)
        succeeded, process_code = (
            classification if classification is not None else (valid_code and code == 0, None)
        )
        success = (attempted and succeeded and not denied and not approval_pending
                   and (not valid_code or code == 0)
                   and not result.get('error') and result.get('success') is not False)
        unverified_patch = self.tool == 'apply_patch' and attempted and not self._local_patch_checked
        if unverified_patch:
            self._patch_tool_completed = success
            success = False
        self.outcome = {
            'exit_code': code if valid_code else None,
            'subprocess_exit_code': process_code,
            'success': success,
            'failed': attempted and not success and not approval_pending,
            'authoritative': attempted and (classification is not None or valid_code),
            'execution_attempted': attempted,
            'blocked': denied,
            'approval_pending': approval_pending,
            'durable_effect_verified': False,
            'output_sha256': digest(result.get('output') or result.get('error') or result.get('stdout') or ''),
        }
        # The app's tools name the record they changed here.
        self._reported = str(result.get('response') or result.get('results') or '')[:500]
        if self.tool.startswith('mcp__email__'):
            # The built-in email server says in its text what the mail server confirmed.
            self._reported = str(result.get('stdout') or result.get('error') or result.get('stderr') or '')[:500]
        if self.tool == 'write_file' and result.get('write_noop') is True:
            self.outcome['write_noop'] = True
        if unverified_patch:
            rollback = self.patch_rollback
            self.outcome.update(
                authoritative=True,
                backend_reported_success=any(
                    step['stage'] == 'patch_backend_reported_success' for step in self.transitions
                ),
                mutation_attempted=self.patch_mutation_attempted,
                patch_rollback=rollback,
                effect_uncertain=rollback != 'restored_locally',
            )
        self.transition('outcome', **self.outcome)

    def acknowledge_broker_settlement(self, settlement) -> None:
        commit = settlement.kind == 'verified_commit'
        success = commit and self._patch_tool_completed
        self.outcome.update(
            success=success,
            failed=not success and not self.outcome['approval_pending'],
            mutation_attempted=settlement.mutation_attempted,
            durable_effect_verified=commit,
            broker_settlement=settlement.kind,
            broker_transaction_id=settlement.transaction_id,
            effect_uncertain=settlement.kind == 'uncertain_partial',
        )
        self.transition('broker_settlement_acknowledged', **self.outcome)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ApprovalEvidence:
    """Evidence from earlier invocations of the same paused user turn."""

    effects: Any
    events: tuple[dict[str, Any], ...]
    partial_reads: tuple[str, ...]
    versions: dict[str, str]
    requirements: Any


@dataclass
class ActionJournal:
    run_id: str = field(default_factory=lambda: uuid4().hex)
    actions: list[ActionReceipt] = field(default_factory=list)
    workspace: str = ''
    observed_artifacts: tuple[str, ...] = ()
    parent_run_id: str | None = None
    # Durable Wave 4 effect log, shared across one run lineage; None disables.
    effects: Any = field(default=None, repr=False, compare=False)
    completion_requirements: Any = field(default=None, repr=False, compare=False)
    # Calls that were refused before they became actions. They are no receipts.
    refused_calls: list[dict[str, str]] = field(default_factory=list, repr=False, compare=False)
    _approval_evidence: ApprovalEvidence | None = field(default=None, repr=False, compare=False)
    _dispatches: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    def pause_evidence(self) -> ApprovalEvidence:
        previous = self._approval_evidence
        events = tuple(event for event in self.evidence_events() if event['execution_attempted'])
        versions = dict(previous.versions) if previous is not None else {}
        observed = {}
        for event in events:
            if event['action_id'].startswith(self.run_id + ':'):
                observed.update(event['artifact_versions'])
        versions.update(observed)
        # Include explicit filesystem effects even when the caller supplied
        # no artifact declaration. Their settled paths already belong to this
        # invocation's EffectLog.
        for entry in self.effect_entries():
            assessment = entry['assessment']
            if (not assessment.action_id.startswith(self.run_id + ':')
                    or assessment.execution.value != 'reported_success'):
                continue
            for path in entry['paths']:
                identity = artifact_identity(path, self.workspace)
                if self.workspace and identity.startswith('workspace:') and identity not in observed:
                    versions[identity] = artifact_version(path, self.workspace)
        return ApprovalEvidence(self.effects, events, self.partial_reads(), versions, self.completion_requirements)

    def resume_evidence(self, evidence: ApprovalEvidence) -> None:
        self._approval_evidence = evidence
        self.effects = evidence.effects
        if evidence.requirements is not None:
            self.completion_requirements = evidence.requirements
            self.observed_artifacts = evidence.requirements.required_artifacts

    def evidence_order(self) -> dict[str, int]:
        previous = self._approval_evidence.events if self._approval_evidence is not None else ()
        ids = [event['action_id'] for event in previous] + [action.action_id for action in self.actions]
        return {action_id: position for position, action_id in enumerate(ids, 1)}

    def effect_entries(self) -> list[dict[str, Any]]:
        """Effect assessments ordered against this journal's actions.

        Ordinal is the 1-based position of the action in this journal, so the
        ledger can compare effects with receipt-derived evidence. Effects from
        other journals in the lineage carry no ordinal here.
        """
        if self.effects is None:
            return []
        order = self.evidence_order()
        changes = {action.action_id: action.artifact_changes for action in self.actions}
        history = self.effects.history()
        entries = []
        for assessment in self.effects.assessments():
            claim = history.claim(assessment.effect_id)
            outcome = history.latest_outcome(assessment.effect_id)
            entries.append({
                'ordinal': order.get(assessment.action_id), 'assessment': assessment,
                'tool': claim.operation.tool, 'unknown_scope': claim.unknown_scope, 'external': claim.external,
                'paths': tuple(ref.location[-1] for ref in claim.impact_scope if ref.kind.value == 'filesystem'),
                'mutation_attempted': bool(outcome and outcome.facts.mutation_attempted),
                'artifact_changes': changes.get(assessment.action_id),
            })
        return entries

    def partial_reads(self) -> tuple[str, ...]:
        """Read actions in this journal whose admitted observation was partial."""
        if self.effects is None:
            return ()
        mine = {action.action_id for action in self.actions}
        previous = self._approval_evidence.partial_reads if self._approval_evidence is not None else ()
        return previous + tuple(o.source_action_id for o in self.effects.history().observations
                                if o.source_action_id in mine and o.mechanism.value == 'filesystem_read'
                                and o.coverage.value == 'partial')

    def capture_versions(self, action: ActionReceipt) -> None:
        if self.workspace:
            action.artifact_versions = {
                artifact_identity(path, self.workspace): artifact_version(path, self.workspace)
                for path in self.observed_artifacts
            }

    def write_stamps(self) -> dict[str, tuple[int, int, int] | None]:
        return {artifact_identity(path, self.workspace): artifact_write_stamp(path, self.workspace)
                for path in self.observed_artifacts}

    def propose(self, block: Any, call_id: str = '', native_call: dict | None = None) -> ActionReceipt:
        native = native_call or {}
        function = native.get('function') or native
        if not isinstance(function, dict):
            function = {}
        action = ActionReceipt(
            action_id=f'{self.run_id}:action:{len(self.actions) + 1}', call_id=call_id,
            proposed_tool=str(block.tool_type), proposed_arguments=str(block.content),
            provider_arguments=deepcopy(function.get('arguments')),
            provider_tool=str(function.get('name') or ''),
            tool=str(block.tool_type), arguments=str(block.content),
        )
        action.transition('proposed')
        self.actions.append(action)
        return action

    def to_list(self) -> list[dict[str, Any]]:
        return [action.to_dict() for action in self.actions]

    def evidence_events(self) -> list[dict[str, Any]]:
        previous = self._approval_evidence
        inherited = []
        if previous is not None:
            stale = frozenset(
                identity for identity, version in previous.versions.items()
                if identity.startswith('workspace:') and (
                    version in {'missing-or-unreadable', 'unobserved'}
                    or artifact_version('/workspace/' + identity.removeprefix('workspace:'), self.workspace) != version
                )
            )
            inherited = [{**event, 'stale_artifacts': event.get('stale_artifacts', frozenset()) | stale}
                         for event in previous.events]
        return inherited + [dict(tool=a.tool, command=a.arguments,
                     exit_code=(a.outcome or {}).get('exit_code'),
                     subprocess_exit_code=(a.outcome or {}).get('subprocess_exit_code'),
                     error=not a.operation_succeeded,
                     operation_success=a.operation_succeeded,
                     effect_uncertain=(a.outcome or {}).get('effect_uncertain', False),
                     operation_authoritative=(a.outcome or {}).get('authoritative', False),
                     execution_attempted=a.execution_attempted,
                     write_noop=(a.outcome or {}).get('write_noop', False),
                     blocked=(a.outcome or {}).get('blocked', False),
                     approval_required=(a.outcome or {}).get('approval_pending', False),
                     action_id=a.action_id, execution_id=a.execution_id,
                     reported=getattr(a, '_reported', ''),
                     resource_commit=getattr(a, '_resource_commit', None),
                     artifact_versions=a.artifact_versions, artifact_changes=a.artifact_changes)
                for a in self.actions if a.outcome is not None]


def note_refused_call(tool: str, arguments: Any, reason: str) -> None:
    """Remember a call that was refused before it became an action, and after which action that was."""
    journal = _JOURNAL.get()
    if journal is not None:
        earlier = journal._approval_evidence.events if journal._approval_evidence is not None else ()
        after = journal.actions[-1].action_id if journal.actions else earlier[-1]['action_id'] if earlier else ''
        journal.refused_calls.append({
            'tool': str(tool or ''), 'command': arguments if isinstance(arguments, str) else json.dumps(arguments, default=str),
            'reported': str(reason or '')[:500], 'after': after})


_JOURNAL: ContextVar[ActionJournal | None] = ContextVar('runtime_action_journal', default=None)
_ACTION: ContextVar[ActionReceipt | None] = ContextVar('runtime_current_action', default=None)


@contextmanager
def bind_journal(journal: ActionJournal):
    token = _JOURNAL.set(journal)
    action_token = _ACTION.set(None)
    try:
        yield journal
    finally:
        _ACTION.reset(action_token)
        _JOURNAL.reset(token)


def current_journal() -> ActionJournal | None:
    return _JOURNAL.get()


def current_action_receipt() -> ActionReceipt | None:
    """Identify the pre-proposed action for trusted Gate08 ingress.

    The holder must still authenticate the invocation, task and exact receipt.
    A copied context can identify an action but carries no dispatch authority.
    """
    return _ACTION.get()


def record_resource_commit(commit: ResourceCommit) -> None:
    """Attach the persistence owner's acknowledged commit to the dispatch."""
    from dataclasses import replace

    from .authority import active_request_authority

    receipt = current_action_receipt()
    authority = active_request_authority()
    owned = commit.owner or (authority is not None and is_local_operator(authority.owner))
    if owned and receipt is not None and receipt.execution_attempted:
        receipt._resource_commit = (commit if authority is None else replace(
            commit, session_id=str(authority.session_id or ''), project_id=authority.project_id,
            actor=str(getattr(authority, 'owner', '') or '')))


def record_local_patch_post_state() -> None:
    action = _ACTION.get()
    if action is not None and action.tool == 'apply_patch' and action.execution_attempted:
        action._local_patch_checked = True
        action.transition('local_patch_post_state_checked')


def record_legacy_patch_progress(disposition: str) -> None:
    """Record progress from the in-process compatibility patch producer."""
    action = _ACTION.get()
    if action is None or action.tool != 'apply_patch' or not action.execution_attempted:
        return
    if disposition == 'mutation_attempted':
        action.transition('patch_mutation_attempted')
    elif disposition == 'backend_reported_success':
        action.transition('patch_backend_reported_success')
    else:
        action.transition('patch_rollback', disposition=disposition)


def dispatch_identity(action_id: str) -> str:
    return action_id + ":execution:1"


def propose_action(block: Any, call_id: str = '', native_call: dict | None = None) -> ActionReceipt | None:
    journal = _JOURNAL.get()
    return journal.propose(block, call_id, native_call) if journal else None


def mark_authorized() -> None:
    action = _ACTION.get()
    if action is not None and not any(t['stage'] == 'authorized' for t in action.transitions):
        action.transition('authorized', authority='existing_dispatcher_policy')


def _current_hook(journal: ActionJournal | None, action: ActionReceipt | None) -> Any:
    try:
        from .runtime_hooks import current_runtime_hook
    except ModuleNotFoundError as error:
        if error.name != f"{__package__}.runtime_hooks":
            raise
        return None
    action_id = action.action_id if action is not None else None
    return current_runtime_hook(None, role="DISPATCH", action_id=action_id)


def mark_dispatch() -> None:
    action = _ACTION.get()
    if action is not None and action.execution_id is None:
        journal = _JOURNAL.get()
        hook = _current_hook(journal, action)
        if hook is not None and not getattr(action, '_prepared_by_hook', False):
            from .durability.contracts import Conflict
            raise Conflict("Direct un-prepared mark_dispatch refused when runtime hook is enrolled")
        if journal is not None and journal.effects is not None:
            # Durable claim first. If it cannot be persisted this raises and
            # the action stays undispatched: the backend is never invoked.
            from .effect_adapters import begin_effect
            capture = begin_effect(journal, action)
            journal._dispatches[action.action_id] = capture
            if capture.claim is not None:
                action.transition('effect_claimed', effect_id=capture.claim.effect_id,
                                  sequence=capture.claim.sequence)
        mark_authorized()
        action.execution_id = dispatch_identity(action.action_id)
        action.transition('dispatched', execution_id=action.execution_id)


def record_dispatch_result(*, succeeded: bool, subprocess_exit_code: int | None = None) -> None:
    """Attach the backend adapter's settlement facts to the entered dispatch."""
    action = _ACTION.get()
    if action is None:
        return
    if (type(succeeded) is not bool
            or subprocess_exit_code is not None and type(subprocess_exit_code) is not int):
        raise TypeError("Invalid dispatch result classification")
    if not action.execution_attempted or hasattr(action, '_dispatch_result'):
        raise RuntimeError("Dispatch result requires a single entered operation")
    action._dispatch_result = (succeeded and subprocess_exit_code in (None, 0), subprocess_exit_code)


async def dispatched(operation):
    """Record an actual backend invocation, distinct from router admission."""
    action = _ACTION.get()
    journal = _JOURNAL.get()
    entered = False
    started = False
    try:
        hook = _current_hook(journal, action)
        if hook is None:
            mark_dispatch()
            started = True
            return await operation
        if action is None:
            from .durability.contracts import Conflict
            raise Conflict("dispatched called with active hook but no active action")

        from .durability.contracts import Conflict
        from .effect_adapters import begin_effect, capture_dispatch
        if journal is None or action.execution_id is not None or hasattr(action, '_entry_disposition'):
            raise Conflict("Exact unentered action and journal required")
        capture = capture_dispatch()
        reservation = await hook.reserve(journal, action, capture)
        journal._dispatches[action.action_id] = capture
        action._entry_disposition = "UNENTERED_UNKNOWN"
        if journal.effects is None:
            raise Conflict("Canonical effect writer unavailable")
        capture = begin_effect(journal, action, capture=capture)
        if capture.claim is not None:
            action.transition('effect_claimed', effect_id=capture.claim.effect_id,
                              sequence=capture.claim.sequence)

        permit = await hook.grant(reservation, capture)
        try:
            with hook.enter_dispatch(permit):
                # Immediately record consumption, even if subsequent bookkeeping fails.
                entered = True
                action._prepared_by_hook = True
                action.execution_id = dispatch_identity(action.action_id)
                mark_authorized()
                action.transition('dispatched', execution_id=action.execution_id)
                started = True
                return await operation
        except BaseException:
            if not entered:
                try:
                    await hook.abandon(permit, reason_ref="dispatch_entry_refused")
                except BaseException:
                    logging.getLogger(__name__).warning('Dispatch abandonment unacknowledged', exc_info=True)
                else:
                    action._entry_disposition = "ABANDONED"
            raise
    finally:
        if not started:
            close = getattr(operation, 'close', None)
            if close is not None:
                close()


def _settle(journal: ActionJournal | None, action: ActionReceipt, **outcome: Any) -> None:
    hook = _current_hook(journal, action)
    capture = journal._dispatches.pop(action.action_id, None) if journal is not None else None

    append_disp = "FAILED"
    failure_ref = None
    outcome_sequence = None
    recorded = None
    entry = getattr(action, '_entry_disposition', "UNENTERED")

    if action.execution_id is not None:
        entry = "ENTERED_READ" if capture is not None and capture.read_only else "ENTERED_UNKNOWN"
    if action.execution_id is not None and journal is not None and journal.effects is not None and capture is not None:
        from .effect_adapters import settle_effect
        try:
            recorded = settle_effect(journal, action, capture, **outcome)
            if journal.effects.degraded or (capture.claim is not None and journal.effects.path is None):
                append_disp = "UNKNOWN"
                failure_ref = "effect_evidence_unacknowledged"
            elif recorded is not None:
                from .effects import ExecutionOutcome
                append_disp = "RECORDED"
                outcome_sequence = recorded.sequence
                if recorded.execution in (ExecutionOutcome.REPORTED_SUCCESS, ExecutionOutcome.FAILED) and not capture.claim.external:
                    entry = "ENTERED_OUTCOME"
            elif capture.claim is not None:
                failure_ref = "effect_outcome_not_appended"
        except Exception:  # noqa: BLE001 - bookkeeping must not alter the tool result
            # The claim stays unsettled (ATTEMPTED), which assesses as pending
            # with possible impact: conservative, never a manufactured success.
            journal.effects.degraded = True
            append_disp = "UNKNOWN"
            failure_ref = "effect_outcome_append_failed"
            logging.getLogger(__name__).warning('Effect outcome could not be recorded', exc_info=True)

    if outcome.get("error") is not None:
        import asyncio
        err = outcome["error"]
        failure_ref = failure_ref or ("dispatch_cancelled" if isinstance(err, asyncio.CancelledError) else "dispatch_failed")
    elif outcome.get("result") is not None:
        res = outcome["result"]
        if action.outcome is not None and not action.outcome["success"]:
            failure_ref = failure_ref or ("dispatch_refused" if action.execution_id is None else "tool_failed")

    if hook is not None:
        from .durability.contracts import SettlementV1
        receipt = SettlementV1(
            journal=journal,
            action=action,
            capture=capture,
            dispatch_id=action.execution_id,
            append_disposition=append_disp,
            result_ref=(capture.document_commit.witness.reference if append_disp == "RECORDED"
                        and capture.document_commit is not None else None),
            failure_ref=failure_ref,
            entry_disposition=entry,
            outcome_sequence=outcome_sequence,
        )
        try:
            hook.operation_settled(receipt)
        except Exception:
            action.execution_path = "unknown"
            logging.getLogger(__name__).warning('Hook operation_settled delivery failed', exc_info=True)
            raise
        if (outcome.get("error") is None
                and action.execution_id is not None
                and action.operation_succeeded
                and entry == "ENTERED_OUTCOME"
                and append_disp == "RECORDED"
                and capture is not None
                and capture.document_commit is not None
                and receipt.result_ref == capture.document_commit.witness.reference):
            action.execution_path = "durable_native"
            action.outcome['durable_effect_verified'] = True
            action.transition('durable_effect_verified', result_ref=receipt.result_ref)
        else:
            action.execution_path = "unknown"
    if append_disp == "RECORDED" and recorded.broker_settlement is not None:
        action.acknowledge_broker_settlement(recorded.broker_settlement)


def mark_operation_started(backend: str, **details: Any) -> None:
    action = _ACTION.get()
    if action is not None:
        action.operation_started = True
        action.transition('operation_started', backend=backend, **details)


async def execute_action(executor, action: ActionReceipt | None, block: Any, **kwargs):
    """Adapter binds the proposal across async tool-task execution and cleanup."""
    if action is not None:
        action.normalize(block, 'agent_loop compatibility adapters')
    token = _ACTION.set(action)
    try:
        return await executor(block, **kwargs)
    finally:
        _ACTION.reset(token)


def record_action(func):
    call_signature = signature(func)

    @wraps(func)
    async def wrapped(*args, **kwargs):
        bound = call_signature.bind(*args, **kwargs)
        block = bound.arguments['block']
        action = _ACTION.get() or propose_action(block)
        token = _ACTION.set(action)
        try:
            try:
                journal = current_journal()
                before, stamps = {}, {}
                if action is not None:
                    action.normalize(block, 'dispatcher input')
                    if journal is not None and journal.workspace:
                        journal.capture_versions(action)
                        before = dict(action.artifact_versions)
                        # Only a file writer can attest a same-content rewrite.
                        # A subprocess can update timestamps without writing.
                        if action.tool in {"write_file", "edit_file"}:
                            stamps = journal.write_stamps()
                description, result = await func(*args, **kwargs)
                if action is not None:
                    journal = current_journal()
                    if journal is not None:
                        journal.capture_versions(action)
                        if result.get('workspace_view') is not None:
                            action.artifact_changes = []
                        elif journal.workspace:
                            written = journal.write_stamps() if stamps else {}
                            action.artifact_changes = [
                                key for key, value in action.artifact_versions.items()
                                if before.get(key) != value or stamps.get(key) != written.get(key)
                            ]
                    if 'BLOCKED' in description and action.execution_id is None:
                        # A read of a note that does not exist was not refused.
                        if not result.get('record_not_found'):
                            action.transition('authorization_denied', reason=str(result.get('error', '')))
                        action.finish({**result, 'blocked': True})
                    else:
                        action.finish(result)
            except BaseException as exc:
                if action is not None:
                    action.transition('interrupted', category=type(exc).__name__)
                    action.finish({'error': type(exc).__name__})
                    try:
                        _settle(current_journal(), action, error=exc)
                    except BaseException as delivery_exc:
                        logging.getLogger(__name__).warning('Settlement delivery failed', exc_info=True)
                        raise exc from delivery_exc
                raise

            if action is not None:
                # Settlement delivery is outside the producer's exception path.
                _settle(journal, action, result=result)
                broker = action.broker_outcome()
                if broker is not None:
                    settlement = action.outcome.get('broker_settlement')
                    result = {**result, 'success': action.operation_succeeded,
                              'operation_settlement': settlement or 'unverified',
                              'effect_uncertain': action.outcome['effect_uncertain']}
                    if settlement is None:
                        message = 'Broker outcome evidence could not be recorded.'
                        result.update(failure_kind='effect_evidence_unacknowledged',
                                      settlement_message=message, error=message)
                    elif settlement == 'uncertain_partial':
                        result['settlement_message'] = 'Patch effect is unverified; the mutation may have occurred.'
            return description, result
        finally:
            _ACTION.reset(token)

    return wrapped
