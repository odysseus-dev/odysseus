"""Runtime hook ABI v1 protocol definitions and lookup.

Integration-owned and dormant baseline. When dormant, current_runtime_hook returns None.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, ContextManager, Literal, Protocol, TYPE_CHECKING
from weakref import WeakValueDictionary

if TYPE_CHECKING:
    from .durability.contracts import SettlementV1


@dataclass(frozen=True)
class RoundExitV1:
    round_id: str
    exit_disposition: Literal["CLEAN", "FAILED", "UNKNOWN"]
    cleanup_disposition: Literal["CLEAN", "FAILED", "UNKNOWN"]
    failure_ref: str | None = None


def __getattr__(name: str) -> Any:
    if name == "SettlementV1":
        # Preserve the ABI import without loading B2 on legacy entry.
        from .durability.contracts import SettlementV1

        return SettlementV1
    if name == "ToolAuthorizationRevokedError":
        from .durability.contracts import ToolAuthorizationRevokedError

        return ToolAuthorizationRevokedError
    raise AttributeError(name)


class RuntimeHook(Protocol):
    abi_version: Literal["1"]

    def require_owner(self, invocation: Any) -> None:
        ...

    def register_dispatch(self, task: Any, action_id: str) -> None:
        ...

    def bind_effective_authority(self, action_id: str, base: Any, effective: Any) -> None:
        ...

    def require_dispatch_base(self, action: Any, base: Any) -> None:
        ...

    def refuse_unqualified_dispatch(self, action: Any) -> None:
        ...

    def dispatch_exited(self, task: Any, action_id: str, disposition: Any) -> Awaitable[None] | None:
        ...

    def round_started(self, round_id: str) -> None:
        ...

    def round_exited(self, receipt: RoundExitV1) -> None:
        ...

    @property
    def document_creation_enabled(self) -> bool:
        ...

    def load_persisted_history(self) -> list[dict]:
        ...

    def validate_document_turn(self, messages: Any) -> None:
        ...

    async def execute_document_creation(self) -> dict:
        ...

    def authorize_document_commit(self, connection: Any, prepared: Any) -> tuple:
        ...

    async def reserve(self, journal: Any, action: Any, capture: Any) -> object:
        ...

    async def grant(self, reservation: Any, capture: Any) -> object:
        ...

    def enter_dispatch(self, permit: Any) -> ContextManager[None]:
        ...

    async def abandon(self, permit: Any, *, reason_ref: str) -> None:
        ...

    def operation_settled(self, receipt: SettlementV1) -> None:
        ...


_BOUND_RESOLVER: ContextVar[Any] = ContextVar("runtime_hook_resolver", default=None)
_ENROLLED_JOURNALS: WeakValueDictionary[str, Any] = WeakValueDictionary()


@dataclass
class _DispatchStart:
    invocation: Any
    action: Any
    owner: asyncio.Task
    child: asyncio.Task
    gate: asyncio.Event
    consumed: bool = False


_PENDING_START: ContextVar[_DispatchStart | None] = ContextVar("pending_dispatch_start", default=None)
_RESTRICTION: ContextVar[tuple[Any, Any, Any] | None] = ContextVar("dispatch_restriction", default=None)


@contextmanager
def _gated_dispatch_start(child: asyncio.Task, gate: asyncio.Event):
    """Issue a task registration only while ToolTask owns its closed start gate."""
    if _BOUND_RESOLVER.get() is None:
        yield
        return
    from .invocation import current_invocation

    invocation = current_invocation()
    if invocation is None:
        raise RuntimeError("Dispatch start requires the bound invocation")
    actions = invocation.journal.actions
    proof = _DispatchStart(invocation, actions[-1] if actions else None, asyncio.current_task(), child, gate)
    token = _PENDING_START.set(proof)
    try:
        yield
    finally:
        proof.consumed = True
        _PENDING_START.reset(token)


def _claim_gated_dispatch(task: asyncio.Task, invocation: Any, action: Any) -> bool:
    proof = _PENDING_START.get()
    if (proof is None or proof.consumed or proof.gate.is_set()
            or proof.owner is not asyncio.current_task() or proof.child is not task
            or proof.invocation is not invocation or proof.action is not action):
        return False
    proof.consumed = True
    return True


def _bind_gated_restriction(hook: RuntimeHook, action: Any, base: Any, effective: Any) -> None:
    """Hand the exact restriction returned by the dispatcher's Gate08 seam to its holder."""
    token = _RESTRICTION.set((action, base, effective))
    try:
        hook.bind_effective_authority(action.action_id, base, effective)
    finally:
        _RESTRICTION.reset(token)


def _is_gated_restriction(action: Any, base: Any, effective: Any) -> bool:
    proof = _RESTRICTION.get()
    return (proof is not None and proof[0] is action and proof[1] is base and proof[2] is effective)


@contextmanager
def bind_runtime_hook_resolver(invocation: Any, resolver: Any):
    """Bind the explicitly held invocation and fence reuse of its journal."""
    journal_id = invocation.journal_invocation_id
    if _BOUND_RESOLVER.get() is not None or journal_id in _ENROLLED_JOURNALS:
        from .durability.contracts import Conflict

        raise Conflict("A new invocation owner and scope are required")
    _ENROLLED_JOURNALS[journal_id] = invocation.journal
    token = _BOUND_RESOLVER.set(resolver)
    try:
        yield
    finally:
        _BOUND_RESOLVER.reset(token)


def current_runtime_hook(invocation: Any, *, role: str, action_id: str | None = None) -> RuntimeHook | None:
    """Lookup active runtime hook for invocation and role. Returns None when dormant."""
    resolver = _BOUND_RESOLVER.get()
    if resolver is not None:
        return resolver(invocation, role=role, action_id=action_id)
    if _ENROLLED_JOURNALS:
        if invocation is None:
            from .invocation import current_invocation

            invocation = current_invocation()
        if invocation is not None and invocation.journal_invocation_id in _ENROLLED_JOURNALS:
            from .durability.contracts import Conflict

            raise Conflict("Invocation enrollment is outside its live scope")
    return None
