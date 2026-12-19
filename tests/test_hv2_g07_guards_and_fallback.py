"""Gate 07 / G07-D: guard typing, advice from the current offer, server fallback.

All behaviour is behind default-off settings; the flag-off rows pin the frozen
Gate 06 text exactly.
"""

import pytest

from src.agent_runtime.recovery_policy import (
    ADHOC_HTTP_GUARD_KIND, FallbackFacts, ResultClass, adhoc_http_guard_message, classify_record,
    fallback_facts_from_events, server_fallback_text,
)
from src.agent_evidence import command_is_test
from src.tool_capabilities import tool_result_is_successful
from tests.hv2_g07_loop_scenarios import (
    EDIT_ARGS, TEST_ARGS, forbid_network, real_failing_test,
)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    attempts = forbid_network(monkeypatch)
    yield attempts
    assert attempts == [], f"the harness attempted network access: {attempts}"


GUARD = "bash: ad-hoc HTTP downloads are disabled when native web tools are available."


# --------------------------------------------------------------------------
# advice derives from the offered set
# --------------------------------------------------------------------------
def test_advice_is_unavailable_without_a_contract():
    assert adhoc_http_guard_message("bash", None) is None


@pytest.mark.parametrize("offered,named,not_named", [
    ({"web_fetch", "bash"}, {"web_fetch"}, {"pdf_extract", "web_search"}),
    ({"pdf_extract", "web_search"}, {"pdf_extract", "web_search"}, {"web_fetch"}),
    ({"pdf_extract", "web_fetch", "web_search"}, {"pdf_extract", "web_fetch", "web_search"}, set()),
])
def test_advice_names_only_offered_tools(offered, named, not_named):
    text = adhoc_http_guard_message("bash", offered)
    assert all(name in text for name in named)
    assert not any(name in text for name in not_named)


def test_advice_with_no_web_tool_offered_does_not_recommend_one():
    text = adhoc_http_guard_message("python", {"bash", "read_file"})
    for name in ("pdf_extract", "web_fetch", "web_search"):
        assert name not in text
    assert "no web or pdf tool is available" in text.lower()


# --------------------------------------------------------------------------
# the real tools: flag off is the legacy result, flag on is typed
# --------------------------------------------------------------------------
def _contract(offered):
    from src.tool_policy import ToolPolicy
    from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
    from src.turn_contract import resolve_turn_contract
    schemas = [s for s in FUNCTION_TOOL_SCHEMAS if s["function"]["name"] in offered | {"bash", "python"}]
    return resolve_turn_contract(
        capabilities={"shell_files"} | ({"search_browser"} if offered & {"web_fetch", "web_search"} else set()),
        schemas=schemas, policy=ToolPolicy())


async def _run_guard(monkeypatch, tool, content, *, flag, offered=None, scoped=True):
    """Run the real tool's guard. ``flag`` is the request-scoped effective setting the coordinator
    would bind; the process-wide settings store is deliberately set to the OPPOSITE so a tool that
    re-read it would be caught. ``scoped=False`` runs the tool outside any coordinator request."""
    import src.settings as settings
    from src.agent_runtime.recovery_policy import RecoveryFlags
    from src.agent_runtime.recovery_scope import bind_recovery_flags
    from src.agent_tools.subprocess_tools import BashTool, PythonTool
    from src.turn_contract import bind_turn_contract
    monkeypatch.setattr(settings, "get_setting",
                        lambda key, default=None: True if (not flag) and key == "hv2_guard_advice" else default)
    instance = BashTool() if tool == "bash" else PythonTool()
    flags = RecoveryFlags(guard_advice=flag) if scoped else None
    with bind_recovery_flags(flags):
        if offered is None:
            return await instance.execute(content, {})
        with bind_turn_contract(_contract(offered)):
            return await instance.execute(content, {})


@pytest.mark.asyncio
@pytest.mark.parametrize("tool,content", [
    ("bash", "curl https://example.test/report.pdf -o r.pdf"),
    ("bash", "wget https://example.test/a"),
    ("python", "import requests\nrequests.get('https://example.test/a')"),
])
async def test_guard_flag_off_result_is_exactly_the_legacy_result(monkeypatch, tool, content):
    result = await _run_guard(monkeypatch, tool, content, flag=False, offered={"web_fetch"})
    assert set(result) == {"error", "exit_code"}
    assert result["exit_code"] == 1
    assert "pdf_extract for online PDFs, web_fetch for a concrete page, or web_search for discovery" in result["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool,content", [
    ("bash", "curl https://example.test/report.pdf -o r.pdf"),
    ("python", "import requests\nrequests.get('https://example.test/a')"),
])
async def test_guard_flag_on_is_typed_and_names_only_offered_tools(monkeypatch, tool, content):
    result = await _run_guard(monkeypatch, tool, content, flag=True, offered={"web_fetch"})
    assert result["failure_kind"] == ADHOC_HTTP_GUARD_KIND
    assert result["exit_code"] == 1 and "blocked" not in result
    assert "web_fetch" in result["error"]
    assert "pdf_extract" not in result["error"] and "web_search" not in result["error"]


@pytest.mark.asyncio
async def test_guard_flag_on_without_a_contract_keeps_legacy_text_but_is_typed(monkeypatch):
    result = await _run_guard(monkeypatch, "bash", "curl https://example.test/a", flag=True)
    assert result["failure_kind"] == ADHOC_HTTP_GUARD_KIND
    assert "pdf_extract for online PDFs" in result["error"]


@pytest.mark.asyncio
async def test_guard_outside_a_coordinator_request_is_always_the_legacy_result(monkeypatch):
    """No request scope means no recorded flag: even a store that says True must not type the result."""
    import src.settings as settings
    monkeypatch.setattr(settings, "get_setting", lambda key, default=None: True)
    from src.agent_tools.subprocess_tools import BashTool
    result = await BashTool().execute("curl https://example.test/a", {})
    assert set(result) == {"error", "exit_code"}


@pytest.mark.asyncio
async def test_a_guard_rejection_is_never_an_informative_negative_result(monkeypatch):
    result = await _run_guard(monkeypatch, "bash", "curl https://example.test/a", flag=True, offered={"web_fetch"})
    assert not tool_result_is_successful(result)
    for content in ("curl https://example.test/a", "python3 -m unittest discover -s tests"):
        assert classify_record("bash", content, result, is_success=tool_result_is_successful,
                               is_test_command=command_is_test) is ResultClass.FAILURE


@pytest.mark.asyncio
async def test_guard_typing_does_not_change_authorization_outcome_mapping(monkeypatch):
    """The effect/journal layers treat only ``*_denied`` kinds as authorization denials."""
    from src.agent_runtime.effects import producer_facts
    result = await _run_guard(monkeypatch, "bash", "curl https://example.test/a", flag=True, offered={"web_fetch"})
    facts = producer_facts(result)
    assert facts.failure_kind == "adhoc_http_guard"
    assert not facts.failure_kind.endswith("_denied")
    assert ADHOC_HTTP_GUARD_KIND == "adhoc_http_guard"


# --------------------------------------------------------------------------
# server-authored fallback text
# --------------------------------------------------------------------------
def test_fallback_text_states_only_what_the_facts_show():
    nothing = server_fallback_text(FallbackFacts())
    assert "No tool call ran." in nothing
    for forbidden in ("search", "edit", "test", "verified", "pass", "created", "gathered"):
        assert forbidden not in nothing.lower().replace("nothing beyond", "")
    rich = server_fallback_text(FallbackFacts(
        attempted=4, succeeded=2, failed=2, not_executed=1, file_changes_observed=1,
        last_failure_tool="bash", last_failure_detail="FAILED (failures=1)",
        stop_reason="consecutive_tool_failures"))
    assert "4 tool call(s) ran: 2 reported success and 2 failed." in rich
    assert "1 call(s) were blocked or not executed." in rich
    assert "1 file change(s) were recorded by the run's change record." in rich
    assert "The last failing call was bash: FAILED (failures=1)" in rich
    assert "repeated tool failures" in rich
    assert "completion" not in rich.lower()      # the gate adds its own verdict; no second one here


def test_fallback_text_makes_no_count_claim_when_counts_cannot_be_reconciled():
    text = server_fallback_text(FallbackFacts(attempted=3, succeeded=1, failed=2, counts_known=False))
    assert "tool call(s) ran" not in text and "No tool call ran" not in text
    assert "could not be confirmed" in text


def test_fallback_facts_count_only_dispatched_calls_as_executed():
    events = [
        {"tool": "edit_file", "exit_code": 0, "execution_attempted": True, "artifact_changes": ["catalog/slug.py"]},
        {"tool": "bash", "exit_code": 1, "execution_attempted": True, "output": "FAILED x\nmore"},
        {"tool": "bash", "exit_code": 1, "execution_attempted": False, "blocked": True, "output": "blocked"},
        {"tool": "web_search", "exit_code": None, "execution_attempted": False},
        "junk",
    ]
    facts = fallback_facts_from_events(events)
    assert (facts.attempted, facts.succeeded, facts.failed, facts.not_executed, facts.file_changes_observed) == (2, 1, 1, 2, 1)
    assert facts.last_failure_tool == "bash" and facts.last_failure_detail == "FAILED x"


# --- P2 (independent review): a file change is claimed only from change evidence ----------------
def test_success_status_and_tool_name_alone_never_claim_a_file_change():
    unverified = fallback_facts_from_events(
        [{"tool": "edit_file", "exit_code": 0, "execution_attempted": True}])      # no change record at all
    assert (unverified.file_changes_observed, unverified.file_changes_unverified) == (0, 1)
    noop = fallback_facts_from_events(
        [{"tool": "edit_file", "exit_code": 0, "execution_attempted": True, "artifact_changes": []}])
    assert (noop.file_changes_observed, noop.file_changes_no_change) == (0, 1)
    seen = fallback_facts_from_events(
        [{"tool": "write_file", "reported_success": True, "execution_attempted": True,
          "artifact_changes": ["a.py"]}])
    assert seen.file_changes_observed == 1
    text = server_fallback_text(unverified)
    assert "no change record exists" in text and "were recorded by the run's change record" not in text
    assert "recorded no change to the file" in server_fallback_text(noop)


def test_result_shapes_without_exit_code_are_not_misreported():
    shapes = [
        # explicit success status from the coordinator's own predicate, no exit code
        {"tool": "read_file", "exit_code": None, "reported_success": True, "execution_attempted": True},
        {"tool": "bash", "exit_code": None, "reported_success": False, "execution_attempted": True,
         "error": "boom"},
        # derived path: no status, no exit code, no error -> unknown, never success or failure
        {"tool": "web_fetch", "execution_attempted": True},
        # derived path: error without exit code is a failure
        {"tool": "python", "execution_attempted": True, "error": "bad"},
        # blocked overrides an explicit success
        {"tool": "bash", "reported_success": True, "blocked": True, "execution_attempted": True},
    ]
    facts = fallback_facts_from_events(shapes)
    assert (facts.attempted, facts.succeeded, facts.failed, facts.status_unknown) == (5, 1, 3, 1)
    text = server_fallback_text(facts)
    assert "1 gave no success status" in text


# the forced final round answers with nothing visible, so the loop reaches its fallback text
EMPTY_FINAL = dict(
    rounds=[[("bash", TEST_ARGS)], [("edit_file", EDIT_ARGS)], [("bash", TEST_ARGS)], ""],
    results={"bash": [real_failing_test("FAILED once"), real_failing_test("FAILED twice")]},
)
CANNED = "I gathered some search results but couldn't pull a clean answer together"


NOOP_EDIT = {"path": "catalog/slug.py", "old_string": "return s", "new_string": "return s"}
