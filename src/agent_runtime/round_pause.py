"""One-use checkpoints for live interactive runs on the server event loop."""
import asyncio
import secrets
import time
from contextlib import contextmanager

_pending = {}


class RoundPause:
    def __init__(self, session, authority, active_run, *, timeout=300):
        self.session = session
        self.authority = authority
        self.workspace = str(getattr(authority, "workspace", "") or "")
        self.active_run = active_run
        self.timeout = timeout
        self.run = None

    @contextmanager
    def checkpoint(self):
        self.run = self.active_run()
        if self.run is None:
            yield None
            return
        self.deadline = time.monotonic() + self.timeout
        self.ready = asyncio.Event()
        token = secrets.token_urlsafe(32)
        _pending[token] = self
        try:
            yield token
        finally:
            _pending.pop(token, None)

    def current(self):
        return (self.run is not None and self.active_run() is self.run
                and self.authority.owner_is_current())

    async def wait(self):
        while self.current():
            if self.ready.is_set():
                yield True
                return
            left = self.deadline - time.monotonic()
            if left <= 0:
                return
            try:
                await asyncio.wait_for(self.ready.wait(), min(10, left))
            except asyncio.TimeoutError:
                yield False


def extend(token, *, run_id, session, owner, workspace):
    """One use per checkpoint. No tool, input or grant can be supplied here."""
    pause = _pending.get(token)
    if (pause is None or not isinstance(token, str) or pause.session != session
            or not isinstance(run_id, str) or not run_id
            or str(pause.run.run_id) != run_id
            or time.monotonic() >= pause.deadline
            or not pause.authority.bound_to(owner=owner, session_id=session, workspace=workspace)
            or not pause.current()):
        return False
    del _pending[token]
    pause.ready.set()
    return True
