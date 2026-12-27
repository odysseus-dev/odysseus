"""Lifespan ownership for an explicitly supplied, offline native domain."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing, contextmanager
from dataclasses import dataclass
import logging
from pathlib import Path
import sqlite3
import sys
from threading import Lock
from typing import Self

from .durability.contracts import Conflict
from .durability.evidence import EffectEvidence
from .durability.ownership import LocalDomainOwnership
from .durability.store import ExecutionStore, StorageSettings
from .invocation_holder import _NativeDocumentArbitration
from .native_serving import CallerLoopPool, ServingLimits
from .resource_arbitration import ArbitrationLimits, ResourceArbitrationUnavailable

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class NativeArbitrationConfig:
    effects_directory: Path
    limits: ArbitrationLimits
    busy_timeout_ms: int
    serving: ServingLimits | None = None

    def __post_init__(self) -> None:
        if type(self.limits) is not ArbitrationLimits:
            raise ValueError("Native arbitration requires explicit limits")
        if type(self.busy_timeout_ms) is not int or not 0 <= self.busy_timeout_ms <= 30000:
            raise ValueError("Invalid bounded Store busy timeout")
        if self.serving is not None and (
            type(self.serving) is not ServingLimits
            # Each worker holds at most one bridge submission, so more workers
            # than the bridge admits would only convert waiting into refusal.
            or self.serving.max_workers > self.limits.max_active + self.limits.max_pending
        ):
            raise ValueError("Serving limits must fit the arbitration bridge")


async def _close_worker_provider_client() -> None:
    """Close the provider client a worker loop owns, if provider code was ever loaded."""
    llm_core = sys.modules.get("src.llm_core")
    if llm_core is not None:
        await llm_core.aclose_loop_http_client()


def _session_is_bound(connection, owner, session):
    return connection.execute(
        "SELECT 1 FROM main.sessions WHERE id=? AND owner=?", (session, owner)
    ).fetchone() is not None


class NativeArbitrationLifecycle:
    """Own admission and drain around the original invocation owners."""

    @classmethod
    def start(cls, config: NativeArbitrationConfig) -> Self:
        from core.database import engine, hv2_bootstrap_ownership

        if type(config) is not NativeArbitrationConfig:
            raise ValueError("Expected explicit native arbitration host configuration")
        url = engine.url
        if url.drivername not in ("sqlite", "sqlite+pysqlite") or url.query or not url.database:
            raise Conflict("Native arbitration requires a regular local SQLite database")
        path = Path(url.database)
        if not path.is_absolute() or not path.is_file():
            raise Conflict("Native arbitration requires the existing canonical SQLite database")
        if hv2_bootstrap_ownership is not None:
            ownership = hv2_bootstrap_ownership
            if ownership.database_path != path or config.effects_directory != ownership.path.parent:
                raise Conflict("Native arbitration configuration differs from the owned startup domain")
            ownership.check()
        else:
            try:
                ownership = LocalDomainOwnership.acquire(path, config.effects_directory, enabled=True)
            except BlockingIOError as error:
                raise Conflict("Native arbitration SQLite domain is already held") from error
        store = ExecutionStore(
            lambda: sqlite3.connect(path),
            settings=StorageSettings("WAL", "FULL", config.busy_timeout_ms),
            ownership=ownership,
            session_binding=_session_is_bound,
            evidence=EffectEvidence(config.effects_directory),
            enabled=True,
        )
        store.initialize()
        lifecycle = cls(store, limits=config.limits, serving=config.serving)
        try:
            lifecycle.serving.start()
        except BaseException:
            lifecycle.close()
            raise
        return lifecycle

    def __init__(self, store: ExecutionStore, *, limits: ArbitrationLimits,
                 serving: ServingLimits | None = None) -> None:
        self._loop = asyncio.get_running_loop()
        self._lock = Lock()
        self._closed = False
        self._owners: dict[asyncio.Task, object] = {}
        self.binding = _NativeDocumentArbitration(store, limits=limits)
        # Workers start only from start(), inside the application lifespan.
        self.serving = CallerLoopPool(serving or ServingLimits.for_arbitration(limits),
                                      loop_finalizers=(_close_worker_provider_client,))

    @contextmanager
    def invocation(self):
        """Register the consuming task through holder cleanup and finalization."""
        task = asyncio.current_task()
        if task is None:
            raise Conflict("Native arbitration requires an invocation owner task")
        if task.cancelling():
            raise asyncio.CancelledError
        scope = object()
        with self._lock:
            if self._closed or not self._loop.is_running():
                raise ResourceArbitrationUnavailable("Native arbitration lifecycle is unavailable")
            if task in self._owners:
                raise Conflict("Native arbitration invocation scope is already active")
            self._owners[task] = scope
        try:
            yield self.binding
        finally:
            with self._lock:
                del self._owners[task]

    def stream(self, turn: Callable[[_NativeDocumentArbitration], AsyncIterator[str]]) -> AsyncIterator[str]:
        """Serve one held turn on a caller-loop worker for an ASGI response.

        ``turn(binding)`` runs in the worker's owner task inside that task's
        invocation scope, so shutdown cancels and drains it like any owner.
        """
        async def owned():
            with self.invocation() as binding:
                async with aclosing(turn(binding)) as stream:
                    async for chunk in stream:
                        yield chunk

        return self.serving.stream(owned)

    def close(self) -> None:
        """Withdraw unaccepted work before requesting cancellation of owners."""
        if asyncio.get_running_loop() is not self._loop:
            raise RuntimeError("Native arbitration belongs to another event loop")
        with self._lock:
            if self._closed:
                return
            self._closed = True
            owners = tuple(self._owners.items())
        self.binding.arbiter.close()
        for task, scope in owners:
            try:
                task.get_loop().call_soon_threadsafe(self._cancel_owner, task, scope)
            except RuntimeError:
                # A closed caller loop does not confirm cleanup. Retain its scope.
                continue
        self.serving.close()

    def _cancel_owner(self, task: asyncio.Task, scope: object) -> None:
        with self._lock:
            current = self._owners.get(task) is scope
        if current and not task.done() and not task.cancelling():
            task.cancel()

    async def drain(self, timeout: float) -> int:
        """Count unfinished scopes, leases and served turns without manufacturing receipts.

        Workers stop only once idle. A worker still running a turn keeps its
        loop so cancellation, cleanup and lease settlement can still arrive.
        """
        self.close()
        deadline = self._loop.time() + max(0, timeout)
        while True:
            with self._lock:
                owners = len(self._owners)
            leases = len(self.binding.arbiter.unresolved_leases)
            turns = self.serving.active_count
            unjoined = self.serving.alive_workers if not turns else 0
            if not owners and not leases and not turns and not unjoined:
                return 0
            remaining = deadline - self._loop.time()
            if remaining <= 0:
                logger.warning(
                    "Native arbitration drain incomplete: %s owner scopes, %s leases, %s served turns,"
                    " %s unjoined workers", owners, leases, turns, unjoined,
                )
                return owners + leases + turns + unjoined
            await asyncio.sleep(min(remaining, 0.02))
