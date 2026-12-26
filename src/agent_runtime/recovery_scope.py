"""Request-scoped carrier for the effective recovery flags (Harness V2 Gate 07).

The coordinator reads the experiment settings once per request
(:class:`~src.agent_runtime.recovery_policy.RecoveryFlags`) and records them in the
run metrics. A tool that must behave consistently with that record (the ad-hoc HTTP
guard) reads the same value from here instead of re-reading the settings store, so
the behaviour and the evidence cannot disagree.

Scope rules, the same as the turn contract and request authority:

* The value lives in a ``ContextVar``. The coordinator binds it inside the tool
  dispatch coroutine, which runs in its own task (``ToolTask`` copies the context),
  so the binding is set and reset in that one task, never leaks to the caller or to
  another request, and needs no cleanup on cancellation beyond the ``finally``.
* Nothing outside the binding sees a value. Code that runs a tool outside the
  coordinator gets ``None`` and must treat every experiment as off.
* It is read-only evidence of what the coordinator decided. It grants, widens or
  denies nothing and is not an authority.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator

from src.agent_runtime.recovery_policy import RecoveryFlags

_FLAGS: ContextVar[RecoveryFlags | None] = ContextVar("hv2_recovery_flags", default=None)


def active_recovery_flags() -> RecoveryFlags | None:
    """The effective flags of the request this code runs in, or ``None`` outside one."""
    return _FLAGS.get()


@contextmanager
def bind_recovery_flags(flags: RecoveryFlags | None) -> Iterator[None]:
    token = _FLAGS.set(flags)
    try:
        yield
    finally:
        _FLAGS.reset(token)
