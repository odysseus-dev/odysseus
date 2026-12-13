"""Trusted, single-invocation enrollment; never an execution permission grant."""
import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import os

from .canonical_errors import RunValidationError


@dataclass
class _Enrollment:
    task: asyncio.Task
    expected: object = None
    authority: object = None
    parent_run_id: str | None = None
    parent_effects: object = None
    invocation: object = None
    active: bool = True


_ENROLLMENT: ContextVar[_Enrollment | None] = ContextVar('canonical_candidate_enrollment', default=None)


def _current_task():
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


@contextmanager
def candidate_enrollment(cohort='synthetic-v1'):
    """Integration may enroll one root invocation; tests use synthetic-v1.

    Copied contexts cannot enroll another task or another journal. No runtime
    context, profile, model response or environment flag creates enrollment.
    Authenticated held integration has its own prepared entry.
    """
    if cohort != 'synthetic-v1':
        raise RunValidationError('Unsupported canonical candidate cohort')
    with _enroll():
        yield


def enroll_held_invocation(holder):
    if holder.d13_request is None:
        raise RunValidationError('Held candidate enrollment requires a prepared D13 request')
    return _enroll(expected=holder.invocation)


def enroll_application_turn(lifecycle):
    """Select a canonical application turn within its producer task.

    The lifecycle is a server-owned selection prerequisite, not an execution
    grant. Gate08 still receives the sealed authority for each operation.
    """
    from .native_lifecycle import NativeArbitrationLifecycle

    if type(lifecycle) is not NativeArbitrationLifecycle or lifecycle._closed:
        raise RunValidationError('Canonical application turn requires an active native lifecycle')
    return _enroll()


def enroll_native_application_invocation(holder, binding):
    """Enroll the exact durable invocation on its native worker owner task."""
    from .invocation_holder import ExecutionInvocationHolder

    if (type(holder) is not ExecutionInvocationHolder
            or holder._native_arbitration is not binding
            or holder.d13_request is not None):
        raise RunValidationError('Native application enrollment requires its exact held invocation')
    return _enroll(expected=holder.invocation)


@contextmanager
def enroll_application_producer(authority, *, owner, session_id, workspace):
    """Reuse an ingress enrollment or bind one explicitly authorized root producer."""
    from .authority import RequestAuthority
    from .invocation import current_invocation
    from .journal import current_journal

    existing = _ENROLLMENT.get()
    if existing is not None:
        if not existing.active or existing.task is not _current_task() or existing.invocation is not None:
            raise RunValidationError('Application enrollment is already consumed or belongs to another task')
        yield
        return
    if (not isinstance(authority, RequestAuthority)
            or not authority.bound_to(owner=owner, session_id=session_id, workspace=workspace)
            or current_invocation() is not None or current_journal() is not None):
        raise RunValidationError('Canonical application producer requires a sealed root authority')
    with _enroll(authority=authority):
        yield


@contextmanager
def enroll_teacher_producer(authority, *, owner, session_id, workspace, parent_run_id):
    """Admit a deferred takeover only within the bound parent effect lineage."""
    from .authority import RequestAuthority
    from .completion import get_takeover_effects
    from .effect_log import EffectLog
    from .invocation import current_invocation
    from .journal import current_journal

    existing = _ENROLLMENT.get()
    parent_effects = get_takeover_effects(parent_run_id) if isinstance(parent_run_id, str) else None
    if (not isinstance(parent_effects, EffectLog)
            or not isinstance(authority, RequestAuthority)
            or not authority.bound_to(owner=owner, session_id=session_id, workspace=workspace)
            or current_invocation() is not None or current_journal() is not None):
        raise RunValidationError('Teacher producer requires the sealed deferred parent effect lineage')
    if existing is not None and (
        not existing.active or existing.task is not _current_task()
        or existing.invocation is None
        or existing.invocation.journal_invocation_id != parent_run_id
        or existing.invocation.journal.effects is not parent_effects
    ):
        raise RunValidationError('Teacher parent does not match the application enrollment')
    with _enroll(authority=authority, parent_run_id=parent_run_id, parent_effects=parent_effects):
        yield


@contextmanager
def _enroll(expected=None, *, authority=None, parent_run_id=None, parent_effects=None):
    task = _current_task()
    if task is None:
        raise RuntimeError('Canonical candidate enrollment requires a consuming task')
    enrollment = _Enrollment(
        task, expected=expected, authority=authority,
        parent_run_id=parent_run_id, parent_effects=parent_effects,
    )
    token = _ENROLLMENT.set(enrollment)
    try:
        yield
    finally:
        enrollment.active = False
        _ENROLLMENT.reset(token)


def candidate_configured():
    return os.getenv('ODYSSEUS_CANONICAL_ENGINE_CANDIDATE', '').lower() in {'1', 'true'}


def candidate_enabled():
    # Read once at entry. A live invocation never switches implementation.
    if not candidate_configured():
        return False
    enrollment = _ENROLLMENT.get()
    if enrollment is None or not enrollment.active:
        return False
    return enrollment.task is _current_task() and enrollment.invocation is None


def require_candidate_invocation(invocation):
    enrollment = _ENROLLMENT.get()
    from .invocation import current_invocation

    if (enrollment is None or not enrollment.active or enrollment.invocation is not None
            or enrollment.task is not _current_task()
            or (enrollment.expected is not None and enrollment.expected is not invocation)
            or (enrollment.authority is not None and (
                invocation.authority is None
                or not invocation.authority.is_policy_restriction_of(enrollment.authority)
            ))
            or invocation.parent_journal_invocation_id != enrollment.parent_run_id
            or (enrollment.parent_effects is not None
                and invocation.journal.effects is not enrollment.parent_effects)
            or current_invocation() is not invocation):
        raise RunValidationError('Invocation does not match the trusted candidate enrollment')
    enrollment.invocation = invocation
