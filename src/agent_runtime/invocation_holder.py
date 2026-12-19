"""Live ownership and cleanup acknowledgments for a dormant B2 invocation."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import ExitStack, aclosing, asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import logging
from threading import Lock
from typing import Any, Literal
from weakref import WeakSet

from src.agent_evidence import CompletionDecision
from src.agent_runtime.authority import RequestAuthority, active_request_authority, bind_request_authority
from src.agent_runtime.durability.contracts import (
    Admission, AttemptAttachmentV1, Conflict, ExecutionCursor, OperationReservation, OutcomeUnknown,
    SavedResultUnavailable, SettlementV1,
)
from src.agent_runtime.durability.sources import (
    SourceReferenceV1, read_context_snapshot, require_context_snapshot_current, resolve_source,
)
from src.agent_runtime.durability.store import ExecutionStore
from src.agent_runtime.invocation import ExecutionInvocation, bind_invocation, current_invocation
from src.agent_runtime.journal import (
    ActionReceipt, current_action_receipt, current_journal, dispatch_identity, dispatched,
)
from src.agent_runtime.live_d13 import D13Request
from src.agent_runtime.resource_arbitration import (
    ArbitrationLimits, CleanupReceipt, CrossLoopResourceArbiter, FixedResourceArbiter,
    LeaseOwner, ResourceClaims, ResourceLease,
)
from src.agent_runtime.runtime_hooks import (
    RoundExitV1, RuntimeHook, _claim_gated_dispatch, _is_gated_restriction, bind_runtime_hook_resolver,
)

logger = logging.getLogger(__name__)

_ACTIVE_HOLDERS: dict[str, ExecutionInvocationHolder] = {}
_SCOPE: ContextVar[ExecutionInvocationHolder | None] = ContextVar("durable_invocation_holder", default=None)
_DISPOSITIONS = frozenset({"CLEAN", "FAILED", "UNKNOWN"})
_ROUND_FAILURE_REFS = {
    "CLEAN": frozenset({None, "provider_round_failed"}),
    "FAILED": frozenset({"provider_transport_cleanup_failed", "provider_round_failure_unobserved"}),
    "UNKNOWN": frozenset({"provider_transport_cleanup_unknown"}),
}
_BLOCKED_FAILURES = frozenset({
    "durable_dispatch_unavailable", "durable_dispatch_not_admitted",
    "durable_result_save_failed", "saved_result_unavailable", "d13_completion_refused",
})


class _FixtureDispatchArbitration:
    """Test host binding for one explicit Store and event loop."""

    def __init__(self, store: ExecutionStore, descriptors: Mapping[str, ResourceClaims], *,
                 limits: ArbitrationLimits,
                 select: Callable[[AttemptAttachmentV1, ActionReceipt], str | None],
                 joined_cleanup: Callable[[ResourceLease, ActionReceipt], CleanupReceipt | None]):
        if type(limits) is not ArbitrationLimits:
            raise ValueError("Fixture dispatch arbitration requires explicit bounds")
        self.store = store
        self.arbiter = FixedResourceArbiter(descriptors, limits=limits)
        self.select = select
        self.joined_cleanup = joined_cleanup


class _NativeDocumentArbitration:
    """Explicit offline host binding shared by the held attempts in one Store."""

    _bindings = WeakSet()
    _binding_lock = Lock()

    def __init__(self, store: ExecutionStore, *, limits: ArbitrationLimits):
        store.ownership.check()
        with self._binding_lock:
            if store.ownership in self._bindings:
                raise Conflict("Native arbitration already owns this Store domain")
            self.arbiter = CrossLoopResourceArbiter(limits=limits)
            self._bindings.add(store.ownership)
        self.store = store


@dataclass
class _Dispatch:
    task: asyncio.Task
    action: ActionReceipt
    effective: RequestAuthority | None = None
    refusal_ref: str | None = None
    settled: bool = False
    exit_disposition: str | None = None
    preparation: Any = None
    capture: Any = None
    reservation: OperationReservation | None = None
    claim_ref: Any = None
    permit: Any = None
    producer_started: bool = False
    arbitration_lease: ResourceLease | None = None
    dispatcher_entered: bool = False
    joined_settlement: SettlementV1 | None = None


def _current_task() -> asyncio.Task | None:
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


class ExecutionInvocationHolder:
    """Own one acknowledged invocation and its synchronous cleanup receipts."""

    abi_version: Literal["1"] = "1"

    def __init__(self, store: ExecutionStore, admission: Admission, invocation: ExecutionInvocation, *,
                 document_source: SourceReferenceV1 | None = None,
                 d13_request: D13Request | None = None,
                 _fixture_arbitration: _FixtureDispatchArbitration | None = None,
                 _native_arbitration: _NativeDocumentArbitration | None = None) -> None:
        if not admission.created or admission.ticket is None or invocation.authority is None:
            raise Conflict("Original live admission required")
        if _fixture_arbitration is not None and (
            type(_fixture_arbitration) is not _FixtureDispatchArbitration
            or _fixture_arbitration.store is not store
            or document_source is not None or d13_request is not None
        ):
            raise Conflict("Fixture arbitration requires its exact Store and a fixture invocation")
        if _native_arbitration is not None and (
            type(_native_arbitration) is not _NativeDocumentArbitration
            or _native_arbitration.store is not store or document_source is None
            or _fixture_arbitration is not None or d13_request is not None
        ):
            raise Conflict("Native arbitration requires its exact Store and a document invocation")
        if d13_request is not None and (
            type(d13_request) is not D13Request or document_source is not None
            or d13_request.enrollment.store is not store
            or d13_request.source.session_incarnation != admission.ticket.session_incarnation
            or not d13_request.source.session_incarnation
        ):
            raise Conflict("D13 source must bind the tracked admission")
        if document_source is not None:
            if type(document_source) is not SourceReferenceV1:
                raise Conflict("Exact persisted document ingress required")
            with store.inspect_snapshot() as connection:
                source = resolve_source(connection, invocation.authority, document_source.message_id,
                                        expected=document_source)
                if source.role != "user":
                    raise Conflict("Document ingress must reference a persisted user turn")
        self._document_source = document_source
        self._fixture_arbitration = _fixture_arbitration
        self._native_arbitration = _native_arbitration
        self._document_turn_checked = False
        self._d13_request = d13_request
        self._d13_captured = False
        cursor, attachment = store.attach_attempt(admission.cursor, admission.ticket, invocation)
        self.cursor, self._body_permit = store.grant_invocation_start(cursor, admission.ticket, attachment)
        self.store = store
        self.admission = admission
        self.attachment = attachment
        self.invocation = invocation
        self.authority = invocation.authority
        self._journal = invocation.journal
        self._effects = self._journal.effects
        self._owner_task: asyncio.Task | None = None
        self._active = False
        self._draining = False
        self._closed = False
        self._consuming = False
        self._producer_finished = False
        self._stream_drained = False
        self._finishing = False
        self._failure_record_attempted = False
        self._cancel_ref: str | None = None
        self._rounds: dict[str, RoundExitV1 | None] = {}
        self._dispatches: dict[str, _Dispatch] = {}
        self._hazards: dict[str, None] = {}
        self._completion_decision: CompletionDecision | None = None
        self.failure_ref: str | None = None

    @property
    def journal_invocation_id(self) -> str:
        return self.attachment.journal_invocation_id

    @property
    def round_receipts(self) -> tuple[RoundExitV1, ...]:
        return tuple(receipt for receipt in self._rounds.values() if receipt is not None)

    @property
    def hazards(self) -> tuple[str, ...]:
        return tuple(self._hazards)

    @property
    def completion_decision(self) -> CompletionDecision | None:
        return self._completion_decision

    def _live(self) -> bool:
        return (self._active and not self._closed and _SCOPE.get() is self
                and _ACTIVE_HOLDERS.get(self.journal_invocation_id) is self
                and current_invocation() is self.invocation and self.invocation.authority is self.authority
                and self.invocation.journal is self._journal and current_journal() is self._journal
                and self._journal.run_id == self.journal_invocation_id
                and self._journal.effects is self._effects
                and self._effects.run_id == self.attachment.root_effect_log_id)

    def require_owner(self, invocation: Any) -> None:
        if (not self._live() or self._owner_task is not _current_task()
                or invocation is not self.invocation or active_request_authority() is not self.authority):
            raise Conflict("Exact live invocation owner required")

    def session_deletion_listener(self, source: SourceReferenceV1):
        """Bind an opt-in committed-delete listener to this body and its stored source row."""
        from core.session_manager import SessionDeletionV1

        self.require_owner(self.invocation)
        if type(source) is not SourceReferenceV1:
            raise Conflict("Persisted invocation source required for deletion cancellation")
        try:
            with self.store.inspect_snapshot() as connection:
                resolve_source(connection, self.authority, source.message_id, expected=source)
        except Exception as error:
            raise Conflict("Persisted invocation source cannot be verified") from error
        owner_task = self._owner_task
        loop = owner_task.get_loop()

        def cancel_deleted_owner():
            if not self._active or self._closed or owner_task.done() or self._cancel_ref is not None:
                return
            # The event can be delivered after ID reuse or a user rename.
            # Verify loss of this exact body's source under its original owner.
            try:
                with self.store.inspect_snapshot() as connection:
                    still_owned = self.store.session_is_current(connection, self.admission.ticket)
            except Exception:
                logger.warning("Committed deletion could not verify the live source identity")
                return
            if not still_owned:
                self._cancel_ref = "session_deleted"
                self._latch(self._cancel_ref)
                owner_task.cancel()

        def on_session_deleted(event):
            if type(event) is SessionDeletionV1 and event.session_id == source.session_id:
                loop.call_soon_threadsafe(cancel_deleted_owner)

        return on_session_deleted

    def _latch(self, reference: str) -> None:
        self._hazards[reference] = None
        if (self.failure_ref is None
                or (self.failure_ref in _BLOCKED_FAILURES and reference not in _BLOCKED_FAILURES)):
            self.failure_ref = reference

    def _record_failure(self, *, preserve_exception: bool = False) -> None:
        """Fence progression through the existing B2 control event stream."""
        ref = self.failure_ref
        if self._failure_record_attempted or ref is None:
            return
        self._failure_record_attempted = True
        ticket = self.admission.ticket
        try:
            if self._cancel_ref is not None:
                self.cursor = self.store.cancel(self.cursor, ticket, reason_ref=self._cancel_ref)
            if ref in _BLOCKED_FAILURES and self._cancel_ref in (None, "saved_result_unavailable"):
                self.cursor = self.store.record_blocked(self.cursor, ticket, reason_ref=ref)
            else:
                self.cursor = self.store.record_interruption(
                    self.cursor, ticket, hazard_ref=ref, reason=self._cancel_ref or "runtime_acknowledgment_failed",
                )
        except BaseException as error:
            self._latch("failure_record_acknowledgment_unavailable")
            logger.warning("Durable failure acknowledgment unavailable")
            if not preserve_exception and not isinstance(error, Exception):
                raise

    def round_started(self, round_id: str) -> None:
        self.require_owner(self.invocation)
        if self._draining or self._hazards:
            raise Conflict("Invocation cannot start another provider round")
        expected = f"{self.journal_invocation_id}:round:{len(self._rounds) + 1}"
        if (type(round_id) is not str or round_id != expected
                or self._producer_finished
                or any(receipt is None for receipt in self._rounds.values())):
            self._latch("provider_round_start_rejected")
            raise Conflict("Unexpected provider round start")
        with self.store.inspect_snapshot() as connection:
            if not self.store.session_is_current(connection, self.admission.ticket):
                self._cancel_ref = "session_incarnation_changed"
                self._latch(self._cancel_ref)
                raise Conflict("Persisted session changed before provider entry")
        self._rounds[round_id] = None

    @property
    def d13_request(self) -> D13Request | None:
        return self._d13_request

    def _require_d13_http_identity(self, connection):
        row = connection.execute("SELECT owner,incarnation FROM main.sessions WHERE id=?",
                                 (self.authority.session_id,)).fetchone()
        if row is None or tuple(row) != (self.authority.owner, self._d13_request.session_incarnation):
            raise Conflict("Authenticated session incarnation changed")

    def capture_d13(self, options, profile):
        """Capture once as owner and issue a private verifier for this snapshot."""
        from src import shutdown

        self.require_owner(self.invocation)
        request = self._d13_request
        if (request is None or self._d13_captured or self._draining or self._hazards
                or profile.name != request.prepared.profile or self.authority.project_id != request.project_id
                or options['endpoint_url'] != request.enrollment.provider.url
                or options['model'] != request.enrollment.provider.model
                or options['turn_contract'] is not request.enrollment.turn_contract
                or options['messages'] != [{"role": "user", "content": request.content}]):
            raise Conflict("D13 capture requires the exact prepared ingress")
        self._d13_captured = True
        owner = self._owner_task
        if owner.cancelling():
            raise asyncio.CancelledError
        cursor, ticket, attachment = self.cursor, self.admission.ticket, self.attachment
        prepared = request.prepared
        with self.store.inspect_context_execution(cursor, ticket, attachment, prepared) as connection:
            self._require_d13_http_identity(connection)
            snapshot = read_context_snapshot(connection, self.authority, current_request=request.source,
                                             protected=request.enrollment.protected)
        record = snapshot["records"][snapshot["current_request_index"]]
        if record["message"] != {"role": "user", "content": request.content}:
            raise Conflict("D13 current occurrence differs from the prepared input")

        # Keep the authoritative object private even from the detached projector.
        from copy import deepcopy
        round_id = f"{self.journal_invocation_id}:round:1"
        child = None
        used = False

        def register(task):
            nonlocal child
            self.require_owner(self.invocation)
            if child is not None or round_id not in self._rounds or self._rounds[round_id] is not None:
                raise Conflict("D13 requires the open provider round")
            child = task

        def recheck(*, final):
            nonlocal used
            if (used or child is None or child is not _current_task() or not self._live()
                    or active_request_authority() is not self.authority
                    or self._draining or self._hazards or self._cancel_ref is not None
                    or self.cursor != cursor or self._rounds.get(round_id, False) is not None):
                raise Conflict("D13 provider round lost its execution owner")
            if owner.cancelling() or child.cancelling() or shutdown.is_shutting_down():
                raise asyncio.CancelledError
            used = final
            with self.store.inspect_context_execution(cursor, ticket, attachment, prepared) as connection:
                self._require_d13_http_identity(connection)
                require_context_snapshot_current(connection, self.authority, snapshot)

        return deepcopy(snapshot), register, recheck

    def refuse_d13_completion(self):
        self._require_exited_owner()
        if self._d13_request is None:
            raise Conflict("D13 completion requires a prepared request")
        self._latch("d13_completion_refused")
        self._record_failure()

    def round_exited(self, receipt: RoundExitV1) -> None:
        self.require_owner(self.invocation)
        try:
            self._accept_round_exit(receipt)
        except BaseException:
            self._latch("provider_round_receipt_rejected")
            raise

    def _accept_round_exit(self, receipt: RoundExitV1) -> None:
        if (type(receipt) is not RoundExitV1 or type(receipt.round_id) is not str
                or type(receipt.exit_disposition) is not str
                or type(receipt.cleanup_disposition) is not str
                or receipt.exit_disposition not in _DISPOSITIONS
                or receipt.cleanup_disposition not in _DISPOSITIONS
                or (receipt.failure_ref is not None and type(receipt.failure_ref) is not str)
                or receipt.failure_ref not in _ROUND_FAILURE_REFS[receipt.cleanup_disposition]
                or (receipt.cleanup_disposition == "CLEAN"
                    and (receipt.exit_disposition == "CLEAN") != (receipt.failure_ref is None))):
            raise Conflict("Malformed provider round receipt")
        if receipt.round_id not in self._rounds or self._rounds[receipt.round_id] is not None:
            raise Conflict("Provider round receipt is unsolicited or repeated")
        if receipt.cleanup_disposition != "CLEAN":
            self._latch(receipt.failure_ref)
        self._rounds[receipt.round_id] = receipt

    def register_dispatch(self, task: Any, action_id: str) -> None:
        self.require_owner(self.invocation)
        if self._draining or self._hazards:
            raise Conflict("Invocation cannot register another dispatch")
        actions = self._journal.actions
        action = actions[-1] if actions else None
        if (self._producer_finished or action is None or type(action_id) is not str
                or action_id != action.action_id or action_id != f"{self.journal_invocation_id}:action:{len(actions)}"
                or action.execution_id is not None or action.outcome is not None
                or len(action.transitions) != 1 or action.transitions[0].get("stage") != "proposed"
                or not isinstance(task, asyncio.Task) or task is self._owner_task or task.done()
                or task.get_loop() is not self._owner_task.get_loop()
                or action_id in self._dispatches or any(prior.task is task for prior in self._dispatches.values())
                or not _claim_gated_dispatch(task, self.invocation, action)):
            self._latch("dispatch_registration_rejected")
            raise Conflict("Exact gated dispatch registration required")
        self._dispatches[action_id] = _Dispatch(task, action)

    def _dispatch_owner(self, action_id: Any) -> _Dispatch:
        state = self._dispatches.get(action_id) if type(action_id) is str else None
        active = active_request_authority()
        if (not self._live() or state is None or state.task is not _current_task()
                or state.exit_disposition is not None or current_action_receipt() is not state.action
                or (active is not self.authority and (state.effective is None or active is not state.effective))):
            raise Conflict("No enrolled dispatch role")
        return state

    def require_dispatch_base(self, action: ActionReceipt, base: Any) -> None:
        state = self._dispatch_owner(action.action_id)
        if self._draining:
            raise Conflict("Invocation is draining its dispatches")
        if self._fixture_arbitration is not None and not state.dispatcher_entered:
            raise Conflict("Fixture dispatch admission required")
        if state.action is not action or base is not self.authority or state.effective is not None:
            self._latch("dispatch_base_authority_rejected")
            raise Conflict("Exact unbound dispatch admission authority required")

    def bind_effective_authority(self, action_id: str, base: Any, effective: Any) -> None:
        state = self._dispatch_owner(action_id)
        self.require_dispatch_base(state.action, base)
        if (not isinstance(effective, RequestAuthority) or effective is base
                or not effective.is_policy_restriction_of(base)
                or not _is_gated_restriction(state.action, base, effective)):
            self._latch("dispatch_effective_authority_rejected")
            raise Conflict("Exact Gate08 authority restriction required")
        state.effective = effective

    def refuse_unqualified_dispatch(self, action: ActionReceipt) -> None:
        state = self._dispatch_owner(action.action_id)
        if state.action is not action or state.effective is None:
            self._latch("dispatch_effective_authority_rejected")
            raise Conflict("Exact Gate08 authority restriction required")
        state.refusal_ref = "durable_dispatch_unavailable"

    @property
    def dispatch_admission(self):
        return self._admit_fixture_dispatch if self._fixture_arbitration is not None else None

    async def _admit_fixture_dispatch(self) -> None:
        """Wait in the exact registered child, immediately before dispatch."""
        fixture = self._fixture_arbitration
        if fixture is None:
            raise Conflict("Fixture arbitration is unavailable")
        state = self._current_dispatch()
        self._require_dispatch_progression(state)
        if state.arbitration_lease is not None:
            raise Conflict("Fixture dispatch already admitted")
        descriptor = fixture.select(self.attachment, state.action)
        if descriptor is None:
            raise Conflict("No qualified fixture resource descriptor")
        owner = LeaseOwner(self.attachment.attempt_id, self.attachment.generation, state.action.action_id)
        state.arbitration_lease = await fixture.arbiter.acquire(descriptor, owner)
        if self._current_dispatch() is not state:
            raise Conflict("Fixture dispatch lost its registered task")
        if fixture.select(self.attachment, state.action) != descriptor:
            raise Conflict("Fixture resource descriptor changed while waiting")
        self._require_dispatch_progression(state)
        state.dispatcher_entered = True

    def dispatch_exited(self, task: Any, action_id: str, disposition: Any) -> Awaitable[None] | None:
        self.require_owner(self.invocation)
        state = self._dispatches.get(action_id) if type(action_id) is str else None
        if (state is None or task is not state.task or not task.done()
                or state.exit_disposition is not None or type(disposition) is not str
                or disposition not in ("CLEAN", "FAILED")):
            self._latch("dispatch_exit_receipt_rejected")
            raise Conflict("Exact joined dispatch exit receipt required")
        state.exit_disposition = disposition
        fixture = self._fixture_arbitration
        if fixture is not None:
            lease = state.arbitration_lease
            if lease is not None:
                released = False
                try:
                    receipt = (fixture.joined_cleanup(lease, state.action) if state.dispatcher_entered
                               else CleanupReceipt(lease, lease.owner, task, "CLEAN"))
                    released = fixture.arbiter.settle(lease, receipt)
                finally:
                    if not released:
                        self._latch("fixture_dispatch_cleanup_unresolved")
            if not state.dispatcher_entered:
                self._latch("durable_dispatch_not_admitted")
                return
        if not state.settled:
            self._latch("dispatch_settlement_receipt_missing")
        if self._native_arbitration is not None and state.arbitration_lease is not None:
            return self._finish_native_dispatch(state)
        return None

    async def _finish_native_dispatch(self, state: _Dispatch) -> None:
        self.require_owner(self.invocation)
        lease = state.arbitration_lease
        try:
            if state.joined_settlement is not None:
                self._link_document_settlement(state, state.joined_settlement)
            elif not state.settled or state.reservation is not None:
                # No verified outcome or uncertain dispatch acknowledgment.
                # Retain the live lease alongside any unresolved Store hold.
                self._latch("native_dispatch_cleanup_unresolved")
                return
            receipt = CleanupReceipt(lease, lease.owner, state.task, state.exit_disposition)
            if not await self._native_arbitration.arbiter.settle(lease, receipt):
                raise Conflict("Native resource lease settlement unacknowledged")
        except BaseException:
            self._latch("native_dispatch_cleanup_unresolved")
            raise

    @property
    def document_creation_enabled(self) -> bool:
        return self._document_source is not None

    def load_persisted_history(self) -> list[dict]:
        from core.session_manager import SessionManager

        self.require_owner(self.invocation)
        with self.store.inspect_snapshot() as connection:
            if not self.store.session_is_current(connection, self.admission.ticket):
                raise Conflict("Persisted session incarnation changed")
            if self._document_source is not None:
                resolve_source(
                    connection,
                    self.authority,
                    self._document_source.message_id,
                    expected=self._document_source,
                )
                return SessionManager.load_durable_context(
                    connection,
                    self.authority.owner,
                    self.authority.session_id,
                    upto_message_id=self._document_source.message_id,
                )
            return SessionManager.load_durable_context(connection, self.authority.owner, self.authority.session_id)

    def validate_document_turn(self, messages) -> None:
        self.require_owner(self.invocation)
        source = self._document_source
        turn = next((message["content"] for message in reversed(messages) if message["role"] == "user"), None)
        with self.store.inspect_snapshot() as connection:
            resolved = resolve_source(connection, self.authority, source.message_id, expected=source)
        if resolved.role != "user" or resolved.body != turn:
            raise Conflict("Canonical turn differs from the persisted document ingress")
        self._document_turn_checked = True

    def _require_dispatch_progression(self, state: _Dispatch) -> None:
        if self._draining or self.failure_ref is not None or self._cancel_ref is not None:
            raise Conflict("Durable invocation is no longer progressing")
        if state.task.cancelling() or self._owner_task.cancelling():
            raise asyncio.CancelledError

    def _current_dispatch(self) -> _Dispatch:
        action = current_action_receipt()
        return self._dispatch_owner(action.action_id if action is not None else None)

    async def execute_document_creation(self):
        from .document_creation import commit_document_creation, prepare_document_creation

        state = self._current_dispatch()
        self._require_dispatch_progression(state)
        if (not self._document_turn_checked or state.preparation is not None or state.effective is None
                or active_request_authority() is not state.effective):
            raise Conflict("Exact Gate08 native document dispatch required")

        async def produce():
            committed = commit_document_creation(prepared)
            if committed.preparation is not prepared or committed.witness is None:
                raise Conflict("Native producer did not acknowledge its committed revision")
            state.capture.document_commit = committed
            return {"action": "create", "doc_id": prepared.resource.record_id, "version": 1,
                    "title": prepared.draft.title, "language": prepared.draft.language,
                    "content": prepared.draft.content, "exit_code": 0}

        with ExitStack() as preparation_scope:
            with self.store.inspect_snapshot() as connection:
                prepared = preparation_scope.enter_context(
                    prepare_document_creation(connection, self.store.ownership, self._document_source))
                prepared.require_uncommitted(connection)
            state.preparation = prepared
            if self._native_arbitration is not None:
                owner = LeaseOwner(self.attachment.attempt_id, self.attachment.generation, state.action.action_id)
                claims = tuple((key, "write") for key in prepared.conflict_keys)
                state.arbitration_lease = await self._native_arbitration.arbiter.acquire(
                    "create_document", claims, owner,
                )
                self._revalidate_native_admission(state)
            return await dispatched(produce())

    def _revalidate_native_admission(self, state: _Dispatch) -> None:
        from src.turn_contract import active_turn_contract

        self._require_dispatch_progression(state)
        prepared = state.preparation
        contract = active_turn_contract()
        if (self._current_dispatch() is not state or prepared.task is not state.task
                or state.arbitration_lease.task is not state.task
                or active_request_authority() is not state.effective or prepared.authority is not state.effective
                or not state.effective.permits(prepared.operation.operation)
                or (contract is not None and not contract.permits("create_document"))):
            raise Conflict("Exact current Gate08 native document admission required")
        prepared.operation.validate()
        with self.store.inspect_snapshot() as connection:
            if not self.store.session_is_current(connection, self.admission.ticket):
                raise Conflict("Persisted session incarnation changed after resource admission")
            prepared.require_policy_current(connection)
            prepared.require_current(connection)
            prepared.require_uncommitted(connection)

    async def reserve(self, journal: Any, action: Any, capture: Any) -> OperationReservation:
        if not self.document_creation_enabled:
            raise Conflict("Durable resource currentness proof unavailable")
        state = self._current_dispatch()
        prepared = state.preparation
        if (prepared is None or state.reservation is not None or journal is not self._journal
                or action is not state.action or prepared.authority is not state.effective
                or capture.owned is not prepared.operation or capture.backend is not prepared.backend
                or any(value is not None for value in (capture.filesystem, capture.process, capture.browser))):
            raise Conflict("Durable resource currentness proof unavailable")
        self._require_dispatch_progression(state)
        reservation = prepared.reservation(journal.run_id, action.action_id)
        self.cursor = self.store.prepare_operation(self.cursor, self.admission.ticket, self.attachment, reservation)
        capture.document_preparation = prepared
        state.capture, state.reservation = capture, reservation
        return reservation

    async def grant(self, reservation: Any, capture: Any) -> object:
        if not self.document_creation_enabled:
            raise Conflict("Durable resource currentness proof unavailable")
        state = self._current_dispatch()
        claim = capture.claim
        if (state.reservation is None or state.reservation is not reservation or state.capture is not capture
                or state.permit is not None or claim is None or capture.read_only or claim.external
                or claim.operation != state.preparation.operation_ref
                or claim.impact_scope != (state.preparation.target,)
                or claim.obligations != (state.preparation.postcondition,)
                or self.store.evidence is None):
            raise Conflict("Durable resource currentness proof unavailable")
        self._require_dispatch_progression(state)
        view = self.store.evidence.synchronize(self.attachment.root_effect_log_id, self.store.ownership)
        if view.history.claim(claim.effect_id) != claim:
            raise Conflict("Canonical claim differs from the exact prepared document creation")
        claim_ref = view.reference("claim", claim.sequence, effect_id=claim.effect_id)

        def revalidate(actual_reservation, connection):
            if actual_reservation is not reservation:
                return False
            self._require_dispatch_progression(state)
            state.preparation.require_policy_current(connection)
            state.preparation.require_current(connection)
            state.preparation.require_uncommitted(connection)
            return True

        self.cursor, state.permit = self.store.grant_dispatch(
            self.cursor, self.admission.ticket, self.attachment, reservation, claim=claim_ref,
            revalidate=revalidate,
        )
        state.claim_ref = claim_ref
        return state.permit

    def enter_dispatch(self, permit: Any):
        if permit is None:
            raise Conflict("No enrolled dispatch permit")
        state = self._current_dispatch()
        if state.permit is not permit:
            raise Conflict("No enrolled dispatch permit")
        @contextmanager
        def enter():
            if self._current_dispatch() is not state:
                raise Conflict("Exact live dispatch task required")
            self._require_dispatch_progression(state)
            with self.store.enter(permit) as entered_cursor:
                if entered_cursor is not None:
                    self.cursor = entered_cursor
                yield

        return enter()

    async def abandon(self, permit: Any, *, reason_ref: str) -> None:
        if permit is None:
            raise Conflict("No enrolled dispatch permit")
        state = self._current_dispatch()
        if state.permit is not permit:
            raise Conflict("No enrolled dispatch permit")
        self.cursor = self.store.abandon_grant(
            self.cursor, self.admission.ticket, self.attachment, state.reservation, permit, reason_ref=reason_ref,
        )

    def authorize_document_commit(self, connection, prepared):
        state = self._current_dispatch()
        self._require_dispatch_progression(state)
        if (state.preparation is not prepared or state.reservation is None or state.claim_ref is None
                or state.producer_started or active_request_authority() is not state.effective
                or (self._native_arbitration is not None and state.arbitration_lease is None)
                or state.action.execution_id != dispatch_identity(state.action.action_id)):
            raise Conflict("Exact prepared and entered native document dispatch required")
        prepared.require_policy_current(connection)
        grant_seq = self.store.require_entered_dispatch(
            connection, self.cursor, self.admission.ticket, self.attachment, state.reservation,
            state.permit, state.claim_ref,
        )
        state.producer_started = True
        return state.reservation, grant_seq

    def operation_settled(self, receipt: SettlementV1) -> None:
        state = self._current_dispatch()
        if (type(receipt) is not SettlementV1 or state.settled
                or receipt.action is not state.action or receipt.journal is not self._journal
                or receipt.capture is not state.capture):
            self._latch("dispatch_settlement_receipt_rejected")
            required = ("unentered dispatch" if state.reservation is None else "dispatch")
            raise Conflict(f"Exact {required} settlement required")
        if state.reservation is None:
            if (state.action.execution_id is not None or receipt.dispatch_id is not None or receipt.result_ref is not None
                    or receipt.append_disposition != "FAILED" or receipt.entry_disposition != "UNENTERED"
                    or receipt.outcome_sequence is not None):
                self._latch("dispatch_settlement_receipt_rejected")
                raise Conflict("Exact unentered dispatch settlement required")
            state.settled = True
            self._latch(state.refusal_ref or "durable_dispatch_not_admitted")
            return

        if receipt.dispatch_id != state.action.execution_id:
            self._latch("dispatch_settlement_receipt_rejected")
            raise Conflict("Exact dispatch identity required for settlement")
        state.settled = True
        committed = state.capture.document_commit
        if (committed is None or receipt.entry_disposition != "ENTERED_OUTCOME"
                or receipt.append_disposition != "RECORDED" or receipt.result_ref != committed.witness.reference):
            self._latch(receipt.failure_ref or "native_document_outcome_unacknowledged")
            if committed is not None:
                raise Conflict("Native document commit has no acknowledged effect settlement")
            return
        if self._native_arbitration is not None:
            state.joined_settlement = receipt
            return
        self._link_document_settlement(state, receipt)

    def _link_document_settlement(self, state: _Dispatch, receipt: SettlementV1) -> None:
        try:
            effect = self.store.evidence.resolve_effect_result(receipt, self.store.ownership)
            self.cursor = self.store.link_evidence(
                self.cursor, self.admission.ticket, self.attachment, state.reservation, references=effect.references,
                result_ref=receipt.result_ref, action_dispatch_id=receipt.dispatch_id,
            )
        except BaseException:
            self._latch("native_document_settlement_unacknowledged")
            raise

    async def _drain_dispatches(self) -> asyncio.CancelledError | None:
        """Retain the body permit and receipt scope until all registered tasks exit."""
        self._draining = True
        live = {state.task for state in self._dispatches.values() if not state.task.done()}
        if live:
            self._latch("dispatch_child_unresolved")
        for task in live:
            if not task.cancelling():
                task.cancel()
        cancellation = None
        while any(not task.done() for task in live):
            try:
                # Waiting on the set keeps owner cancellation out of child cleanup.
                await asyncio.wait(live)
            except asyncio.CancelledError as error:
                if cancellation is None:
                    cancellation = error
        for task in live:
            if not task.cancelled():
                task.exception()
        if any(state.exit_disposition is None for state in self._dispatches.values()):
            self._latch("dispatch_exit_receipt_missing")
        return cancellation

    @asynccontextmanager
    async def scoped_body(self):
        """Keep the one-use body permit through stream and child unwind."""
        owner = _current_task()
        bound = current_invocation()
        authority = active_request_authority()
        if (owner is None or self._owner_task is not None or _SCOPE.get() is not None
                or (bound is not None and bound is not self.invocation)
                or (authority is not None and authority is not self.authority)):
            raise Conflict("A new invocation owner and scope are required")
        with bind_runtime_hook_resolver(self.invocation, active_hook_resolver):
            self._owner_task = owner
            token = _SCOPE.set(self)
            _ACTIVE_HOLDERS[self.journal_invocation_id] = self
            body_failed = False
            try:
                with (bind_request_authority(self.authority), bind_invocation(self.invocation),
                      self.store.enter(self._body_permit)):
                    self._active = True
                    try:
                        self.require_owner(self.invocation)
                        yield self
                    except BaseException:
                        await self._drain_dispatches()
                        raise
                    else:
                        cancellation = await self._drain_dispatches()
                        if cancellation is not None:
                            raise cancellation
                    finally:
                        self._active = False
            except (asyncio.CancelledError, GeneratorExit) as exc:
                body_failed = True
                if self._cancel_ref is None:
                    self._cancel_ref = ("invocation_cancelled" if isinstance(exc, asyncio.CancelledError)
                                        else "consumer_closed")
                self._latch(self._cancel_ref)
                raise
            except OutcomeUnknown:
                body_failed = True
                self._failure_record_attempted = True
                self._latch("persistence_acknowledgment_unknown")
                raise
            except BaseException:
                body_failed = True
                self._latch("invocation_body_failed")
                raise
            finally:
                if any(receipt is None for receipt in self._rounds.values()):
                    self._latch("provider_round_receipt_missing")
                self._closed = True
                try:
                    self._record_failure(preserve_exception=body_failed)
                finally:
                    del _ACTIVE_HOLDERS[self.journal_invocation_id]
                    _SCOPE.reset(token)

    async def consume(self, stream: AsyncGenerator[str, None]) -> AsyncGenerator[str, None]:
        """Own the stream until EOF and acknowledge drain after close returns."""
        self.require_owner(self.invocation)
        if self._consuming:
            raise Conflict("Invocation stream is single use")
        self._consuming = True
        async with aclosing(stream):
            async for chunk in stream:
                yield chunk
            self._producer_finished = True
        self._stream_drained = True

    def _require_exited_owner(self) -> None:
        if (self._owner_task is None or self._owner_task is not _current_task()
                or not self._closed or self._finishing or _SCOPE.get() is not None):
            raise Conflict("Finalization requires the exited invocation's exact owner")

    def record_completion_decision(self, decision: CompletionDecision) -> None:
        self._require_exited_owner()
        if (current_invocation() is not self.invocation or self._completion_decision is not None
                or not isinstance(decision, CompletionDecision)):
            raise Conflict("Exact completion gate decision required")
        self._completion_decision = decision
        if not self._rounds:
            # Preflight can refuse before a provider enters. Record the missing
            # execution acknowledgment even if the consumer never requests save.
            self._latch("invocation_completion_unacknowledged")
            self._record_failure()

    async def complete_and_finalize(
        self,
        *,
        decision: CompletionDecision,
        decision_ref: str,
        session_manager: Any,
        message: Any,
        result_key: str,
    ) -> ExecutionCursor:
        """Save and finalize after producer, stream, and cleanup acknowledgments."""
        self._require_exited_owner()
        if current_invocation() is not None:
            raise Conflict("Completion stream must exit before finalization")
        if self._hazards or not self._rounds or not self._producer_finished or not self._stream_drained:
            self._finishing = True
            if not self._hazards:
                self._latch("invocation_completion_unacknowledged")
            self._record_failure()
            raise Conflict("Invocation cleanup or stream completion is unacknowledged")
        if self._completion_decision is None:
            self._finishing = True
            self._latch("completion_decision_unacknowledged")
            self._record_failure()
            raise Conflict("Canonical completion decision required")
        if decision is not self._completion_decision:
            raise Conflict("Canonical completion decision required")
        self._finishing = True
        if any(receipt.exit_disposition != "CLEAN" for receipt in self.round_receipts) and decision.can_complete:
            self._latch("provider_round_failed")
            self._record_failure()
            raise Conflict("Provider failure cannot finalize as successful")
        failure_stage = "completion_milestone_unavailable"
        try:
            for milestone, reference in (
                ("producer_finished", "producer_exited"),
                ("stream_drained", "stream_closed"),
                ("cleanup_settled", "cleanup_acknowledged"),
            ):
                self.cursor = self.store.milestone(self.cursor, self.admission.ticket, milestone,
                                                   reference=reference)
            failure_stage = "durable_result_save_failed"
            self.cursor, _ = session_manager.save_message_durable(
                self.store, self.cursor, self.admission.ticket, message, result_key=result_key
            )
            failure_stage = "durable_finalization_unavailable"
            self.cursor = self.store.finalize(
                self.cursor, self.admission.ticket, self.attachment,
                decision=decision, decision_ref=decision_ref,
                verify_result=session_manager.verify_durable_result,
            )
        except SavedResultUnavailable:
            self._cancel_ref = "saved_result_unavailable"
            self._latch(self._cancel_ref)
            self._record_failure(preserve_exception=True)
            raise
        except OutcomeUnknown:
            self._failure_record_attempted = True
            self._latch("persistence_acknowledgment_unknown")
            raise
        except Exception:
            self._latch(failure_stage)
            self._record_failure(preserve_exception=True)
            raise
        return self.cursor


def active_hook_resolver(
    invocation: Any, *, role: str, action_id: str | None = None
) -> RuntimeHook | None:
    """Reject wrong-task, copied, nested, or closed enrollment without fallback."""
    holder = _SCOPE.get()
    if holder is None:
        raise Conflict("Invocation enrollment is outside its live scope")
    if role == "OWNER" and action_id is None:
        holder.require_owner(invocation)
        return holder
    if role == "DISPATCH" and (invocation is None or invocation is holder.invocation):
        holder._dispatch_owner(action_id)
        return holder
    raise Conflict("No enrolled dispatch role")
