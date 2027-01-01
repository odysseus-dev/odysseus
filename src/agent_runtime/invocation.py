"""Typed invocation scope over the existing authority and execution journal.

The completion gate creates this boundary after ingress has bound authority.
It does not issue grants, allocate a second identity, or certify completion.
The consuming task retains cancellation and stream-closing ownership.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Iterator

from .journal import ActionJournal, bind_journal
from .identity import JournalInvocationId

if TYPE_CHECKING:
    from core.models import Session
    from .authority import RequestAuthority


INVOCATION_CONTRACT_VERSION = '1.0'


@dataclass(frozen=True)
class InvocationBudget:
    """Original limits; None and zero retain each caller's existing meaning."""

    max_tokens: int | None = None
    max_rounds: int | None = None
    max_tool_calls: int | None = None
    context_length: int | None = None


@dataclass(frozen=True)
class ExecutionInvocation:
    """One completion-gated invocation, including nested journal lineage.

    Identity and effects belong to ``journal``. Its ID is an invocation ID,
    distinct from detached transport runs and future durable attempts.
    ``authority`` is the sealed ingress ceiling by reference, or None for
    legacy gate-only helpers. Dispatch still checks active authority and
    current policy; this object never grants execution permission.

    Model and the three forwarded budget limits also feed main's compact
    adapter. They remain initial inputs, not evolving fallback/accounting
    state. Schema profile and selection stamp describe initial admission.
    Endpoint credentials and provider-native payloads stay in their adapters.
    """

    journal: ActionJournal = field(repr=False)
    authority: RequestAuthority | None = field(repr=False)
    endpoint_url: str | None = field(default=None, repr=False)
    model: str | None = None
    schema_profile: str | None = None
    selection_mode: str | None = None
    budget: InvocationBudget = field(default_factory=InvocationBudget)
    workload: str | None = None
    # Display-only headers from completed mail lookups in this turn.
    email_headers: dict[tuple[str, str, str], tuple[str, str] | None] = field(
        default_factory=dict, repr=False, compare=False)
    # Consult the chat only if an approval needs missing headers.
    history_session: Session | None = field(default=None, repr=False, compare=False)

    @property
    def journal_invocation_id(self) -> JournalInvocationId:
        return JournalInvocationId(self.journal.run_id)

    @property
    def parent_journal_invocation_id(self) -> JournalInvocationId | None:
        parent = self.journal.parent_run_id
        return JournalInvocationId(parent) if parent is not None else None

    @property
    def owner(self) -> str | None:
        return self.authority.owner if self.authority is not None else None

    @property
    def session_id(self) -> str | None:
        return self.authority.session_id if self.authority is not None else None


_INVOCATION: ContextVar[ExecutionInvocation | None] = ContextVar(
    'runtime_execution_invocation', default=None)


def current_invocation() -> ExecutionInvocation | None:
    return _INVOCATION.get()


@contextmanager
def bind_invocation(invocation: ExecutionInvocation) -> Iterator[ExecutionInvocation]:
    """Bind invocation and journal through cleanup and terminal presentation.

    The caller closes its stream inside this scope, in the consuming task.
    Delegating journal binding preserves current-action isolation and nested
    restoration. No authority, task, resource or completion owner is replaced.
    """
    token = _INVOCATION.set(invocation)
    try:
        with bind_journal(invocation.journal):
            yield invocation
    finally:
        _INVOCATION.reset(token)
