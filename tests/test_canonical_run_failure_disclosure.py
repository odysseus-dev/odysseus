"""A run that ends on an exception discloses only what the runtime authored.

The canonical engine's last-resort handler turns an exception into the run's
`event: error`. Diagnostics this runtime raises on purpose (validation,
durability conflicts, dispatch lifecycle) keep their text. Any other exception
is unexpected: its text can carry paths, credentials, request data or stored
records, so the client sees only its type, the terminal event carries no text
of it, and the detail goes to the sanitized server log.
"""
import json
import logging

import pytest

from tests.approval_security_helpers import security_admin  # noqa: F401
from tests.test_canonical_execution_candidate import DONE, request, run, script

SECRET = "fixture-internal-detail /srv/private/odysseus.db token=sk-fixture-not-a-real-credential"


class RaisingHook:
    abi_version = "1"

    def __init__(self, exc):
        self.exc = exc

    def require_owner(self, invocation):
        raise self.exc

    def round_started(self, round_id):
        pass

    def round_exited(self, receipt):
        pass

    def register_dispatch(self, task, action_id):
        pass

    def dispatch_exited(self, task, action_id, disposition):
        pass


@pytest.fixture(autouse=True)
def candidate(monkeypatch):
    monkeypatch.setenv("ODYSSEUS_CANONICAL_ENGINE_CANDIDATE", "true")


async def _fail_with(monkeypatch, security_admin, entry, exc):
    hook = RaisingHook(exc)
    monkeypatch.setattr("src.agent_runtime.runtime_hooks.current_runtime_hook",
                        lambda inv, *, role, action_id=None: hook)
    requests = script(monkeypatch, [])
    chunks, events = await run(request(security_admin, entry), entry)
    assert not requests and DONE not in chunks
    [error] = [json.loads(chunk.split("data: ", 1)[1]) for chunk in chunks if chunk.startswith("event: error")]
    [terminal] = [e["data"] for e in events if e.get("type") == "agent_terminal"]
    return chunks, error, terminal


@pytest.mark.parametrize("entry", ["main", "wrapped"])
@pytest.mark.parametrize("exc", [RuntimeError(SECRET), OSError(13, "Permission denied", "/srv/private/odysseus.db"),
                                 KeyError(SECRET), TypeError(SECRET)])
async def test_an_unexpected_exception_reports_only_its_type(monkeypatch, security_admin, caplog, entry, exc):
    with caplog.at_level(logging.ERROR, logger="src.agent_runtime.canonical_engine"):
        chunks, error, terminal = await _fail_with(monkeypatch, security_admin, entry, exc)
    assert error == {"error": f"Agent run failed ({type(exc).__name__})", "status": 502, "fallback_eligible": False}
    assert terminal["failed"] is True and terminal["failure"] == {"status": 502, "message": "Model request failed (HTTP 502)"}
    for fragment in ("/srv/private", "odysseus.db", "sk-fixture", "fixture-internal-detail"):
        assert not any(fragment in chunk for chunk in chunks), fragment
    # The detail stays server-side, with the credential redacted.
    [record] = [r for r in caplog.records if r.getMessage().startswith("Agent run failed")]
    assert "/srv/private/odysseus.db" in record.getMessage()
    assert "sk-fixture-not-a-real-credential" not in record.getMessage()


@pytest.mark.parametrize("entry", ["main", "wrapped"])
async def test_authored_runtime_diagnostics_stay_visible(monkeypatch, security_admin, entry):
    from src.agent_runtime.durability.contracts import Conflict

    _, error, _ = await _fail_with(monkeypatch, security_admin, entry, Conflict("Exact live invocation owner required"))
    assert error["error"] == "Exact live invocation owner required"
    _, error, _ = await _fail_with(monkeypatch, security_admin, entry, ValueError("Orphaned tool result"))
    assert error["error"] == "Orphaned tool result"
