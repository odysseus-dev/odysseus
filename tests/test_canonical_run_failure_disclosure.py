"""A run that ends on an exception discloses only what the runtime authored.

The canonical engine's last-resort handler turns an exception into the run's
`event: error`. Diagnostics this runtime raises on purpose (validation,
durability conflicts, dispatch lifecycle) keep their text. Any other exception
is unexpected: its text can carry paths, credentials, request data or stored
records, so the client sees only its type, the terminal event carries no text
of it, and the server logs only its type.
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
                                 KeyError(SECRET), TypeError(SECRET), ValueError(SECRET), UnicodeError(SECRET)])
async def test_an_unexpected_exception_reports_only_its_type(monkeypatch, security_admin, caplog, entry, exc):
    with caplog.at_level(logging.ERROR, logger="src.agent_runtime.canonical_engine"):
        chunks, error, terminal = await _fail_with(monkeypatch, security_admin, entry, exc)
    assert error == {"error": f"Agent run failed ({type(exc).__name__})", "status": 502, "fallback_eligible": False}
    assert terminal["failed"] is True and terminal["failure"] == {"status": 502, "message": "Model request failed (HTTP 502)"}
    for fragment in ("/srv/private", "odysseus.db", "sk-fixture", "fixture-internal-detail"):
        assert not any(fragment in chunk for chunk in chunks), fragment
    # Internal detail also stays out of logs.
    [record] = [r for r in caplog.records if r.getMessage().startswith("Agent run failed")]
    assert record.getMessage() == error["error"]
    assert "sk-fixture-not-a-real-credential" not in record.getMessage()


@pytest.mark.parametrize("entry", ["main", "wrapped"])
async def test_authored_runtime_diagnostics_stay_visible(monkeypatch, security_admin, entry):
    from src.agent_runtime.canonical_errors import RunValidationError
    from src.agent_runtime.durability.contracts import Conflict

    _, error, _ = await _fail_with(monkeypatch, security_admin, entry, Conflict("Exact live invocation owner required"))
    assert error["error"] == "Exact live invocation owner required"
    _, error, _ = await _fail_with(monkeypatch, security_admin, entry, RunValidationError("Orphaned tool result"))
    assert error["error"] == "Orphaned tool result"


async def test_validation_recovery_does_not_repeat_internal_detail(monkeypatch, security_admin):
    from src.agent_runtime import canonical_engine
    from tests.test_canonical_execution_candidate import call, frames

    validate = canonical_engine.validate_batch

    def validate_round(result, *args, **kwargs):
        if result.calls:
            raise ValueError(SECRET)
        return validate(result, *args, **kwargs)

    monkeypatch.setattr(canonical_engine, "validate_batch", validate_round)
    requests = script(monkeypatch, [frames(call()), frames(answer="No operation ran.")])
    chunks, events = await run(request(security_admin, "main"))
    assert len(requests) == 2
    assert DONE in chunks
    [output] = [e for e in events if e.get("type") == "tool_output"]
    assert output["execution_attempted"] is False and output["error"] == "Invalid tool call arguments"
    assert not any(e.get("type") == "tool_start" for e in events)
    assert SECRET not in str(chunks) and SECRET not in str(requests[1][0]["messages"])


async def test_admission_error_does_not_repeat_internal_detail(monkeypatch):
    from src.agent_runtime import canonical_adapter

    def fail(*args, **kwargs):
        raise ValueError(SECRET)

    monkeypatch.setattr(canonical_adapter, "enroll_application_producer", fail)
    [chunk] = [c async for c in canonical_adapter.stream_application_turn("", "", [], request_authority=None)]
    error = json.loads(chunk.split("data: ", 1)[1])
    assert error["phase"] == "admission" and error["status"] == 400
    assert error["fallback_eligible"] is False and SECRET not in chunk
