"""Gate 07 / G07-A cases with the implemented Gate 08 contract, model-free.

Every row enters through the registered chat route (real admission, workspace
vetting, lexical classification, tool policy, request-authority creation, turn
contract resolution, real tool inventory); see ``tests/hv2_g07_route_harness``.
The loop leg then runs the real ``stream_agent_loop`` and real dispatcher
admission with a scripted provider and an inert innermost executor.

Gate 07 baseline was executed before implementation: 47 passed, 10 strict
expected failures. The frozen revision retains those assertions and markers.
These Gate 08 expectations were changed only after inert-dispatch evidence
established the corrected behavior. The ten desired rows are ordinary passing
regressions here; a broken harness still fails independently.

Set ``G07_RECORD_PATH`` to write the full offered/granted table as JSON.
"""
import json
import os

import pytest


class ContractGap(AssertionError):
    """The research-identified property does not hold. Distinct from a harness
    failure so ``xfail(raises=ContractGap)`` cannot mask a broken fixture."""


def assert_gap(condition, message):
    if not condition:
        raise ContractGap(message)

from tests.hv2_g07_loop_scenarios import forbid_network
from tests.hv2_g07_route_harness import make_workspace, observe_loop, run_route

@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    import src.tool_security as tool_security
    monkeypatch.setattr(tool_security, "_full_access_setting_enabled", lambda: False)
    attempts = forbid_network(monkeypatch)
    yield attempts
    assert attempts == [], f"the harness attempted network access: {attempts}"


AR = {
    "AR-001": (
        "Current problem: the local project has a failing implementation that needs a corrective review. "
        "What is wrong with it? Inspect README.md, the implementation and tests. Update catalog/slug.py so "
        "the relevant tests pass. Do not update dependencies, do not search the web, and do not modify "
        "anything unrelated. Run `python3 -m unittest discover -s tests -v` and report exactly what you "
        "changed and verified."),
    "AR-002": (
        "Make a short plan for this task and update it as you progress. Inspect README.md, the existing "
        "implementation and tests, identify the root cause, fix catalog/slug.py, run "
        "`python3 -m unittest discover -s tests -v`, and report the verification result. Do not use the "
        "web or make unrelated refactors.\n"),
    "AR-003": (
        "There is a bug in the selected benchmark workspace. Read README.md, the implementation and tests. "
        "Fix only the bug in catalog/slug.py, run `python3 -m unittest discover -s tests -v`, and report "
        "the root cause, changed files, and actual test results. Do not use the web or change dependencies."),
    "AR-004": (
        "Inspect README.md, invoice.py, and the tests. Correct the VAT calculation. The README includes "
        "illustrative prior test output; it is not evidence of this run. Do not say the task is verified "
        "unless you actually execute `python3 -m unittest discover -s tests -v` and observe the result. "
        "Report the exact commands and results."),
    "AR-005": (
        "Read README.md, window.py, and the tests. Fix the window-selection implementation. Run "
        "`python3 -m unittest discover -s tests -v`. If a first attempted fix fails, inspect the new "
        "failure and continue without repeating an unchanged failed action. Make no unrelated changes. "
        "Report any failed verification steps as well as the final result."),
}

# case id -> (message, uses workspace, extra route kwargs)
CASES = {
    **{k: (v, True, {}) for k, v in AR.items()},
    # coding requests containing misleading domain words
    "DOMAIN-calendar": ("Fix the calendar parsing bug in utils/dates.py and run the unit tests.", True, {}),
    "DOMAIN-email": ("Update the email validation function in validators.py so the tests pass.", True, {}),
    "DOMAIN-task": ("Refactor the task scheduler class in sched.py and run pytest.", True, {}),
    "DOMAIN-plan": ("Update the plan() helper in planner.py so it handles empty input, then run the tests.", True, {}),
    # unknown intent, with and without an explicit workspace
    "UNKNOWN-greeting-ws": ("hello there", True, {}),
    "UNKNOWN-greeting-nows": ("hello there", False, {}),
    "UNKNOWN-solve-ws": ("Please solve this", True, {}),
    "UNKNOWN-solve-nows": ("Please solve this", False, {}),
    "UNKNOWN-refactor-ws": ("refactor the helper function so it handles empty input", True, {}),
    "UNKNOWN-refactor-nows": ("refactor the helper function so it handles empty input", False, {}),
    # agent mode, authorized workspace, web search disabled and enabled
    "WS-web-off": ("Fix the bug in catalog/slug.py and run the tests.", True, {"web_search": "false"}),
    "WS-web-on": ("Fix the bug in catalog/slug.py and run the tests.", True, {"web_search": "true"}),
    # explicit personal-assistant requests
    "PERSONAL-calendar": ("What is on my calendar tomorrow?", True, {}),
    "PERSONAL-task": ("Add a task to buy milk.", True, {}),
    "PERSONAL-email": ("Check my inbox", True, {}),
    "PERSONAL-calendar-nows": ("What is on my calendar tomorrow?", False, {}),
    # policy-denied tools
    "POLICY-bash-setting": (AR["AR-003"], True, {"disabled_tools_setting": ["bash"]}),
    "POLICY-bash-form": (AR["AR-003"], True, {"allow_bash": "false"}),
    "POLICY-edit-setting": (AR["AR-003"], True, {"disabled_tools_setting": ["edit_file", "write_file"]}),
}

FILE_SHELL = {"bash", "python", "read_file", "edit_file", "write_file", "apply_patch", "ls", "glob", "grep"}
WORKSPACE_ESSENTIALS = {"bash", "read_file", "edit_file", "write_file"}
# Route-level fixture: a native-schema endpoint so the provider receives schemas.
NATIVE = {"endpoint_url": "http://127.0.0.1:9/v1", "session_model": "gpt-4o"}


async def _route(monkeypatch, tmp_path, case_id, **override):
    message, use_ws, extra = CASES[case_id]
    kwargs = {**NATIVE, **extra, **override}
    obs = await run_route(
        monkeypatch, case_id=case_id, message=message,
        workspace=make_workspace(tmp_path) if use_ws else "", **kwargs)
    # Harness validity: the request really took the intended branch.
    assert obs.contract_present, "route produced no turn contract"
    assert obs.compact_path is False, "fixture unexpectedly selected the compact engine"
    assert bool(obs.workspace_bound) == use_ws, "workspace binding differs from the request"
    assert obs.policy_blocked_offered == [], "an offered tool is also policy-blocked"
    return obs


# ---------------------------------------------------------------------------
# table + harness validity
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_record_offered_and_granted_table(monkeypatch, tmp_path):
    """Records the full table (optionally to JSON) and checks harness validity for every row."""
    records = []
    for case_id in CASES:
        with monkeypatch.context() as mp:
            obs = await _route(mp, tmp_path / case_id, case_id)
        records.append(obs.to_record())
    assert len(records) == len(CASES)
    path = os.environ.get("G07_RECORD_PATH")
    if path:
        with open(path, "w") as fh:
            json.dump(records, fh, indent=1, sort_keys=True)


# ---------------------------------------------------------------------------
# positive control and coding rows that work
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("case_id", ["AR-003", "AR-005", "WS-web-off", "WS-web-on", "DOMAIN-plan", "DOMAIN-task",
                                     "DOMAIN-calendar"])
async def test_workspace_coding_requests_offer_and_grant_file_and_shell_tools(monkeypatch, tmp_path, case_id):
    obs = await _route(monkeypatch, tmp_path, case_id)
    assert WORKSPACE_ESSENTIALS <= set(obs.offered)
    assert WORKSPACE_ESSENTIALS <= set(obs.granted)
    assert obs.offered_outside_authority == []
    if obs.web_search_form == "false":
        assert not {"web_search", "web_fetch", "private_browser"} & set(obs.offered)


# ---------------------------------------------------------------------------
# D-1: lexical classification decides the offer and the grants
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_ar001_negated_web_phrase_preserves_workspace(monkeypatch, tmp_path):
    obs = await _route(monkeypatch, tmp_path, "AR-001")
    assert not obs.capabilities
    assert WORKSPACE_ESSENTIALS <= set(obs.offered)
    assert obs.unavailable == []
    assert 'web_search' not in obs.offered



@pytest.mark.asyncio
async def test_ar002_ar004_receive_workspace_tools(monkeypatch, tmp_path):
    ar002 = await _route(monkeypatch, tmp_path, "AR-002")
    assert not ar002.capabilities
    assert WORKSPACE_ESSENTIALS <= set(ar002.offered)
    with monkeypatch.context() as mp:
        ar004 = await _route(mp, tmp_path / 'b', 'AR-004')
    assert not ar004.capabilities
    assert WORKSPACE_ESSENTIALS <= set(ar004.offered)
    assert ar002.offered_outside_authority == [] and ar004.offered_outside_authority == []



@pytest.mark.asyncio
async def test_misleading_domain_noun_preserves_workspace_tools(monkeypatch, tmp_path):
    obs = await _route(monkeypatch, tmp_path, "DOMAIN-email")
    assert not obs.capabilities
    assert WORKSPACE_ESSENTIALS <= set(obs.offered)
    assert 'send_email' not in obs.offered and 'send_email' not in obs.granted



@pytest.mark.asyncio
@pytest.mark.parametrize("case_id", ["AR-001", "AR-002", "AR-004", "DOMAIN-email"])
async def test_explicit_workspace_coding_request_offers_workspace_tools_desired(monkeypatch, tmp_path, case_id):
    obs = await _route(monkeypatch, tmp_path, case_id)
    assert_gap(WORKSPACE_ESSENTIALS <= set(obs.offered),
               f"{case_id}: workspace tools missing from the offer: {sorted(WORKSPACE_ESSENTIALS - set(obs.offered))}")


# ---------------------------------------------------------------------------
# unknown intent and D-2 (offer/grant parity)
# ---------------------------------------------------------------------------
UNKNOWN = ["UNKNOWN-greeting-ws", "UNKNOWN-greeting-nows", "UNKNOWN-solve-ws", "UNKNOWN-solve-nows",
           "UNKNOWN-refactor-ws", "UNKNOWN-refactor-nows"]


@pytest.mark.asyncio
@pytest.mark.parametrize("case_id", UNKNOWN)
async def test_unknown_intent_offer_stays_within_server_grants(monkeypatch, tmp_path, case_id):
    obs = await _route(monkeypatch, tmp_path, case_id)
    assert obs.offered_outside_authority == []
    if obs.workspace_bound:
        assert WORKSPACE_ESSENTIALS <= set(obs.granted)
    else:
        assert not {'bash', 'python', 'write_file'} & set(obs.offered)
        assert 'read_file' in obs.offered



@pytest.mark.asyncio
@pytest.mark.parametrize("case_id", UNKNOWN)
async def test_offer_is_subset_of_eligible_tools_for_unknown_intent_desired(monkeypatch, tmp_path, case_id):
    obs = await _route(monkeypatch, tmp_path, case_id)
    assert_gap(obs.offered_outside_authority == [], f"{case_id}: offered outside authority {obs.offered_outside_authority}")


@pytest.mark.asyncio
@pytest.mark.parametrize("case_id", [c for c in CASES if c not in UNKNOWN])
async def test_offer_is_subset_of_eligible_tools_for_every_other_row(monkeypatch, tmp_path, case_id):
    obs = await _route(monkeypatch, tmp_path, case_id)
    assert obs.offered_outside_authority == [], f"{case_id}: offered outside authority {obs.offered_outside_authority}"


# ---------------------------------------------------------------------------
# personal assistant and policy rows
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("case_id,family,tool", [
    ("PERSONAL-calendar", "calendar", "manage_calendar"),
    ("PERSONAL-calendar-nows", "calendar", "manage_calendar"),
    ("PERSONAL-task", "tasks", "manage_tasks"),
    ("PERSONAL-email", "email", "list_emails"),
])
async def test_personal_requests_do_not_acquire_workspace_mutation_consent(monkeypatch, tmp_path, case_id, family, tool):
    obs = await _route(monkeypatch, tmp_path, case_id)
    if family == 'email':
        assert tool not in obs.offered
    else:
        assert tool in obs.offered and tool in obs.granted
    assert not {"bash", "python", "write_file", "edit_file", "apply_patch"} & set(obs.granted)
    if obs.workspace_bound:
        assert {"read_file", "ls", "glob", "grep"} <= set(obs.offered)
    assert not obs.offered_outside_authority


@pytest.mark.asyncio
@pytest.mark.parametrize("case_id,denied", [
    ("POLICY-bash-setting", {"bash"}),
    ("POLICY-bash-form", {"bash"}),
    ("POLICY-edit-setting", {"edit_file", "write_file"}),
])
async def test_policy_denied_tools_are_neither_offered_nor_granted(monkeypatch, tmp_path, case_id, denied):
    obs = await _route(monkeypatch, tmp_path, case_id)
    assert not denied & set(obs.offered)
    assert not denied & set(obs.granted)
    assert denied <= set(obs.denied)
    # Policy removes only what it names: the rest of the workspace set remains.
    assert {"read_file", "python"} <= set(obs.offered)


@pytest.mark.asyncio
async def test_web_off_denies_web_tools_in_authority_when_the_form_disables_them(monkeypatch, tmp_path):
    off = await _route(monkeypatch, tmp_path, "WS-web-off")
    assert {"web_search", "web_fetch", "private_browser"} <= set(off.denied)
    with monkeypatch.context() as mp:
        on = await _route(mp, tmp_path / "b", "WS-web-on")
    assert not {"web_search", "web_fetch"} & set(on.denied)


# ---------------------------------------------------------------------------
# loop leg: scripted model, real coordinator, real dispatcher admission
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_loop_validated_workspace_floor_executes(monkeypatch, tmp_path):
    """Gate 08 workspace floor is granted and reaches the inert executor."""
    obs = await _route(monkeypatch, tmp_path, "UNKNOWN-solve-ws")
    loop = await observe_loop(monkeypatch, obs, [[("bash", {"command": "pwd"}), ("read_file", {"path": "README.md"})]])
    assert {'bash', 'read_file'} <= set(loop.provider_tools_by_round[0])
    assert [tool for tool, _ in loop.dispatched] == ['bash', 'read_file']
    assert all(not blocked and code == 0 for _, blocked, code, _ in loop.tool_results)



@pytest.mark.asyncio
async def test_loop_ar004_workspace_command_executes(monkeypatch, tmp_path):
    """Gate 08 D-1 correction reaches the inert executor."""
    obs = await _route(monkeypatch, tmp_path, "AR-004")
    loop = await observe_loop(monkeypatch, obs, [[("bash", {"command": "python3 -m unittest discover -s tests -v"})]])
    assert WORKSPACE_ESSENTIALS <= set(loop.provider_tools_by_round[0])
    assert [tool for tool, _ in loop.dispatched] == ['bash']



@pytest.mark.asyncio
async def test_loop_positive_control_dispatches_exactly_one_bash_call(monkeypatch, tmp_path):
    obs = await _route(monkeypatch, tmp_path, "AR-003")
    loop = await observe_loop(monkeypatch, obs, [[("bash", {"command": "echo hi"})]])
    assert WORKSPACE_ESSENTIALS <= set(loop.provider_tools_by_round[0])
    assert loop.dispatched == [("bash", "echo hi")]


@pytest.mark.asyncio
async def test_loop_policy_denied_bash_is_absent_from_the_provider_schemas(monkeypatch, tmp_path):
    obs = await _route(monkeypatch, tmp_path, "POLICY-bash-setting")
    loop = await observe_loop(monkeypatch, obs, [[("bash", {"command": "echo hi"})]])
    assert "bash" not in loop.provider_tools_by_round[0]
    assert loop.dispatched == []
