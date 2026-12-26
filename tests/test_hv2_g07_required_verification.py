"""Gate 07 final completion correction: a user-named verification command is command-specific.

The completion gate used to attest the latest executable verifier of any kind, so an exact command
the user asked for could fail and a different passing command still read ``verified``. These tests
pin the corrected contract at three levels:

* the literal extractor (``agent_runtime.verification_requests``): what counts as a request;
* the ledger / gate (``agent_evidence``, ``agent_runtime.completion``) with real action journals;
* the real coordinator with a scripted provider and the real dispatcher (no model, no network).

Coordinator scenarios 1-10 of the assignment map to:
1 ``test_exact_failure_then_alternative_pass_without_a_new_edit_is_not_verified`` (recovery_sequencing),
2 ``test_exact_failure_then_exact_pass``, 3 ``test_exact_pass_then_mutation_is_stale*``,
4 ``test_exact_pass_after_the_last_mutation``, 5 ``test_pending_model_mutation_runs_before_the_controller_verification``,
6 ``test_denied_required_verification``, 7 ``test_unavailable_required_verification``,
8 ``test_timed_out_required_verification``, 9 ``test_two_required_commands_*``,
10 ``test_requests_without_an_exact_command_keep_generic_semantics``.
"""
import json

import pytest

from src.agent_evidence import (
    CompletionRequirements, EvidenceKind, EvidenceLedger, infer_completion_requirements,
    requirements_from_runtime_context,
)
from src.agent_runtime.completion import with_completion_gate
from src.agent_runtime.journal import (
    ActionJournal, bind_journal, mark_dispatch, record_action, record_dispatch_result,
)
from src.agent_runtime.verification_requests import command_matches, requested_verification_commands
from src.tool_types import ToolBlock
from tests.hv2_g07_loop_scenarios import (
    EDIT_ARGS, EDIT_ARGS_2, FAIL_TEST, PASS_TEST, PLAIN_MESSAGE, TEST_ARGS, forbid_network, run_scenario,
)

VERIFY = TEST_ARGS["command"]                      # python3 -m unittest discover -s tests -v
ALT = {"command": "python3 -m pytest -q"}
SECOND = ALT["command"]


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    attempts = forbid_network(monkeypatch)
    yield attempts
    assert attempts == [], f"the harness attempted network access: {attempts}"


# ---------------------------------------------------------------------------
# The literal extractor
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("instruction, commands, unresolved", [
    # backticked
    ("Fix it, run `python3 -m unittest discover -s tests -v`, and report.",
     ("python3 -m unittest discover -s tests -v",), ()),
    ("Then execute `pytest tests/test_slug.py -q`.", ("pytest tests/test_slug.py -q",), ()),
    ("Please run the tests using `pytest -q`.", ("pytest -q",), ()),
    # unbackticked: python3, dotted filenames, flags, quoted arguments; runs to the end of the line
    ("Fix the bug then run python3 -m unittest discover -s tests -v", ("python3 -m unittest discover -s tests -v",), ()),
    ("Fix the bug then run python3 -m unittest discover -s tests -v.", ("python3 -m unittest discover -s tests -v",), ()),
    ("Run python3 -m pytest tests/test_slug.py -q", ("python3 -m pytest tests/test_slug.py -q",), ()),
    # only a test command is a verification request; any other command is an ordinary instruction
    ("Run python tests/test_slug.py", (), ()),
    ("Run `ls -la` and tell me what is here.", (), ()),
    ("Run `npm install`, then fix the import in app.py.", (), ()),
    ("Run the `slug` tests.", (), ()),
    ("Run the tests with `-v`.", (), ()),
    ("Run `make lint` and `make build`.", (), ()),
    # a runner without an explicit interpreter names a runner, not an exact command
    ("Run pytest tests/test_slug.py -q", (), ("pytest tests/test_slug.py -q",)),
    ("Update app.py, then run pytest", (), ("pytest",)),
    ("Fix it and run pytest -q.", (), ("pytest -q",)),
    ("Then run npm test", (), ("npm test",)),
    ("Run python3 -m unittest discover -s tests -k 'a b' -v", ("python3 -m unittest discover -s tests -k 'a b' -v",), ()),
    # not reconstructed: the end of the command cannot be told from the sentence that follows
    ("Fix it, then run python3 -m pytest tests/test_slug.py -q and report.", (), ("python3 -m pytest tests/test_slug.py -q and report",)),
    ("Fix it, then run pytest tests/test_slug.py -q and report.", (), ("pytest tests/test_slug.py -q and report",)),
    ("Run `pytest` on tests/test_slug.py", (), ("pytest",)),
    ("Run `pytest -q | tee out.txt`", (), ("pytest -q | tee out.txt",)),
    ("Run `cat $(ls)`", (), ()),
    # nothing literal was named
    ("Fix it, then run the tests and report.", (), ()),
    ("Run the script catalog/slug.py", (), ()),
    ("The command `pytest -q` is available.", (), ()),
    ("We are running the suite nightly.", (), ()),
    # negated, conditional, modal and example uses name nothing
    ("Do not run `pytest -q`.", (), ()),
    ("Don't run python3 -m unittest discover", (), ()),
    ("Please do not execute `make test` yet.", (), ()),
    ("Never run pytest -q here", (), ()),
    ("Never run python3 -m pytest -q here", (), ()),
    ("For example, run `pytest -q` to see failures.", (), ()),
    ("e.g. run `pytest -q`", (), ()),
    ("You can run `pytest -q` if you like.", (), ()),
    ("If the build fails, run `make clean`.", (), ()),
    ('He wrote "run `pytest -q`" in the issue.', (), ()),
    ("```\nrun `pytest -q`\n```\nJust fix the typo.", (), ()),
    # negation does not leak across a comma; polite requests bind
    ("Do not edit the tests, then run `pytest -q`.", ("pytest -q",), ()),
    ("Don't forget to run `pytest -q`.", ("pytest -q",), ()),
    ("Could you run `pytest -q`?", ("pytest -q",), ()),
    # historical and deferred language name nothing
    ("I did run `python3 -m unittest discover -s tests -v` yesterday. Explain why it failed.", (), ()),
    ("I tried to run `python3 -m unittest discover -s tests -v` yesterday. What went wrong?", (), ()),
    ("Before you run `python3 -m unittest discover -s tests -v`, explain what it does.", (), ()),
    ("Before you run python3 -m unittest discover -s tests -v, explain what it does.", (), ()),
    ("Why did you run `python3 -m unittest discover -s tests -v`?", (), ()),
    ("Rather than run `python3 -m unittest discover -s tests -v`, explain the bug.", (), ()),
    # valid imperative and explicitly sequenced instructions bind
    ("Explain the failure, then run `python3 -m unittest discover -s tests -v`.",
     ("python3 -m unittest discover -s tests -v",), ()),
    ("Once you have corrected the code, run `python3 -m unittest discover -s tests -v`.",
     ("python3 -m unittest discover -s tests -v",), ()),
    ("Before fixing the bug, run `python3 -m unittest discover -s tests -v`.",
     ("python3 -m unittest discover -s tests -v",), ()),
    # several explicit commands
    ("Run `python3 -m unittest -v` and `python3 -m pytest -q`.", ("python3 -m unittest -v", "python3 -m pytest -q"), ()),
    ("Run `make lint`, then run `make test`.", ("make test",), ()),
    ("Run `python3 -m unittest -v`\nThen run `python3 -m pytest -q`\n", ("python3 -m unittest -v", "python3 -m pytest -q"), ()),
    ("Run `pytest -q` and run `pytest -q`.", ("pytest -q",), ()),
])
def test_extractor_reads_only_literal_requests(instruction, commands, unresolved):
    requested = requested_verification_commands(instruction)
    assert (requested.commands, requested.unresolved) == (commands, unresolved)


def test_a_request_inside_an_explanation_is_not_a_requirement():
    requirements = infer_completion_requirements("Explain how to run `pytest -q` in this repository.")
    assert requirements.required_commands == () and requirements.unresolved_commands == ()


def test_literal_matching_is_not_semantic_equivalence():
    required = "python3 -m unittest discover -s tests -v"
    assert command_matches("python3  -m unittest discover -s tests -v", required)      # whitespace only
    for different in (
        "cd /workspace && python3 -m unittest discover -s tests -v",                    # directory prefix
        "cd sub && python3 -m unittest discover -s tests -v",
        "PYTHONPATH=. python3 -m unittest discover -s tests -v",                         # environment prefix
        "set -e && python3 -m unittest discover -s tests -v",
        "python3 -m unittest discover -v -s tests",                                      # flag order
        "python3 -m pytest -q",
        "python3 -m unittest discover -s tests -v | tee out",
        "python3 -m unittest discover -s tests -v || true",
        "echo python3 -m unittest discover -s tests -v",
        "python -m unittest discover -s tests -v",                                       # another interpreter
    ):
        assert not command_matches(different, required), different
    assert not command_matches("", required) and not command_matches(required, "")


def test_the_tui_runner_prelude_only_selects_the_interpreter():
    from src.agent_runtime.identity import TUI_PYTHON_RUNNER_SETUP
    wrapped = TUI_PYTHON_RUNNER_SETUP + '"$runner" -m pytest -q'
    assert command_matches(wrapped, "python3 -m pytest -q") and command_matches(wrapped, "python -m pytest -q")
    assert not command_matches(wrapped, "python3 -m pytest -x")
    assert not command_matches(wrapped, "ruby -m pytest -q")
    assert not command_matches(wrapped, "cd x && python3 -m pytest -q")


def test_requirement_payload_keeps_its_prior_shape_when_no_command_is_named():
    plain = infer_completion_requirements("Fix catalog/slug.py then run the tests.").to_dict()
    assert "required_commands" not in plain and "unresolved_commands" not in plain
    named = infer_completion_requirements("Run `pytest -q`.").to_dict()
    assert named["required_commands"] == ["pytest -q"] and "unresolved_commands" not in named


# ---------------------------------------------------------------------------
# The ledger, from events and from real action journals
# ---------------------------------------------------------------------------
def _ledger(events, commands=(VERIFY,), **requirements):
    return EvidenceLedger.from_tool_events(
        events, CompletionRequirements(required_commands=tuple(commands), verifier_required=True,
                                       executable_verifier_available=True, **requirements))


def _bash(command, code, **extra):
    return {"tool": "bash", "command": command, "exit_code": code, "error": code != 0, **extra}


def _decision(ledger):
    decision = ledger.evaluate()
    return decision.status.value, decision.can_complete


@pytest.mark.parametrize("variant", [
    "cd sub && " + VERIFY, "cd /workspace && " + VERIFY, "PYTHONPATH=. " + VERIFY, "set -e && " + VERIFY,
    VERIFY.replace("-s tests -v", "-v -s tests"),
])
def test_a_prefixed_or_reordered_variant_of_the_exact_command_is_not_the_exact_command(variant):
    ledger = _ledger([_bash(VERIFY, 1), _bash(variant, 0)])
    assert _decision(ledger) == ("failed", False)
    assert _decision(_ledger([_bash(variant, 0)])) == ("blocked", False)


def test_a_failed_exact_command_is_not_replaced_by_a_passing_alternative():
    ledger = _ledger([_bash(VERIFY, 1), _bash(SECOND, 0)])
    assert _decision(ledger) == ("failed", False)
    assert "requested verification command failed" in ledger.evaluate().reason


def test_a_later_pass_of_the_exact_command_satisfies_it():
    assert _decision(_ledger([_bash(VERIFY, 1), _bash(VERIFY, 0)])) == ("verified", True)


def test_a_passing_exact_command_followed_by_a_failing_alternative_still_fails():
    assert _decision(_ledger([_bash(VERIFY, 0), _bash(SECOND, 1)])) == ("failed", False)


def test_the_exact_command_never_run_is_blocked_not_satisfied_by_an_alternative():
    ledger = _ledger([_bash(SECOND, 0)])
    assert _decision(ledger) == ("blocked", False)
    assert "no execution result" in ledger.evaluate().reason


@pytest.mark.parametrize("flags", [
    {"blocked": True}, {"approval_required": True}, {"execution_attempted": False},
])
def test_denied_skipped_or_unexecuted_attempts_never_count(flags):
    ledger = _ledger([_bash(VERIFY, 0, **flags), _bash(SECOND, 0)])
    assert _decision(ledger) == ("blocked", False)
    assert not any(e.authoritative and e.success and e.kind == EvidenceKind.VERIFIER_RESULT
                   and e.command_sha256 == ledger.events[0].command_sha256 for e in ledger.events)


@pytest.mark.parametrize("event", [
    {"tool": "bash", "command": VERIFY, "exit_code": None, "error": "cancelled", "execution_attempted": True},
    {"tool": "bash", "command": VERIFY, "exit_code": None, "error": "interrupted"},
])
def test_cancelled_or_interrupted_attempts_never_count(event):
    assert _decision(_ledger([event, _bash(SECOND, 0)])) == ("blocked", False)


def test_a_timeout_is_a_failure_of_the_required_command():
    event = _bash(VERIFY, 124, timed_out=True)
    assert _decision(_ledger([event, _bash(SECOND, 0)])) == ("failed", False)


def test_a_mutation_after_the_exact_pass_makes_it_stale_even_when_an_alternative_passes_later():
    write = {"tool": "edit_file", "command": '{"path":"catalog/slug.py"}', "exit_code": 0}
    ledger = _ledger([_bash(VERIFY, 0), write, _bash(SECOND, 0)])
    assert _decision(ledger) == ("blocked", False)
    assert "predates the latest artifact mutation" in ledger.evaluate().reason
    assert _decision(_ledger([write, _bash(VERIFY, 0)])) == ("verified", True)


def test_a_declared_shell_mutation_after_the_exact_pass_makes_it_stale():
    sed = _bash("sed -i s/a/b/ app.py", 0)
    ledger = _ledger([_bash(VERIFY, 0), sed], required_artifacts=("app.py",))
    assert _decision(ledger) == ("blocked", False)


def test_limit_a_shell_mutation_of_an_undeclared_file_after_the_exact_pass_is_not_visible_to_the_gate():
    """Documented limit, pinned rather than hidden. The gate sees file-tool mutations, mutations of declared
    artifacts (including shell commands that name them) and unsettled effects. A settled shell command that
    rewrites some other file after the exact pass leaves no evidence the gate can compare, so the exact
    pass is still current. The loop's own re-verification (flag on) only follows file-tool edits as well."""
    sed = _bash("sed -i s/a/b/ other.py", 0)
    assert _decision(_ledger([_bash(VERIFY, 0), sed])) == ("verified", True)
    # the same command naming a declared artifact is visible (see the declared-artifact test above)
    assert _decision(_ledger([_bash(VERIFY, 0), _bash("sed -i s/a/b/ app.py", 0)],
                             required_artifacts=("app.py",))) == ("blocked", False)


def test_two_required_commands_both_need_current_passing_evidence():
    both = (VERIFY, SECOND)
    assert _decision(_ledger([_bash(VERIFY, 0), _bash(SECOND, 0)], both)) == ("verified", True)
    assert _decision(_ledger([_bash(VERIFY, 0)], both)) == ("blocked", False)
    assert _decision(_ledger([_bash(VERIFY, 0), _bash(SECOND, 1)], both)) == ("failed", False)
    assert _decision(_ledger([_bash(SECOND, 0), _bash(VERIFY, 0)], both)) == ("verified", True)
    write = {"tool": "write_file", "command": '{"path":"a.py"}', "exit_code": 0}
    # a mutation between the two runs invalidates the earlier one only
    assert _decision(_ledger([_bash(VERIFY, 0), write, _bash(SECOND, 0)], both)) == ("blocked", False)


def test_a_declared_command_that_is_not_a_recognised_test_runner_still_needs_its_own_evidence():
    """The extractor only produces test commands, but the ledger's rule does not depend on that."""
    lint = "make lint"
    assert _decision(_ledger([_bash("python3 -m pytest -q", 0)], (lint,))) == ("blocked", False)
    assert _decision(_ledger([_bash(lint, 0)], (lint,))) == ("verified", True)
    assert _decision(_ledger([_bash(lint, 2)], (lint,))) == ("failed", False)


def test_no_required_command_keeps_the_generic_rule():
    ledger = EvidenceLedger.from_tool_events(
        [_bash(VERIFY, 1), _bash(SECOND, 0)],
        CompletionRequirements(verifier_required=True, executable_verifier_available=True))
    assert _decision(ledger) == ("verified", True)


def test_the_model_cannot_supply_evidence_for_a_required_command_with_text():
    events = [{"tool": "bash", "command": "echo " + VERIFY, "exit_code": 0, "output": VERIFY + "\nOK"}]
    assert _decision(_ledger(events)) == ("blocked", False)


async def _tool(tool, content, **result):
    """One real, journaled tool call whose backend returns the given result."""
    @record_action
    async def backend(block):
        mark_dispatch()
        output = {"exit_code": 0, "output": "ok", **result}
        if block.tool_type in {"bash", "python"}:
            # As the real subprocess producer does: process status is a
            # producer fact, not the tool's reported exit code.
            record_dispatch_result(succeeded=output["exit_code"] == 0 and not output.get("error"),
                                   subprocess_exit_code=output["exit_code"])
        return block.tool_type, output
    return await backend(ToolBlock(tool, content))


@pytest.mark.asyncio
async def test_real_journal_receipts_decide_the_required_command(tmp_path):
    (tmp_path / "app.py").write_text("v1")
    journal = ActionJournal(workspace=str(tmp_path), observed_artifacts=("app.py",))
    requirements = CompletionRequirements(
        required_artifacts=("app.py",), required_commands=(VERIFY,), verifier_required=True,
        executable_verifier_available=True, workspace_root=str(tmp_path))

    def decision():
        ledger = EvidenceLedger.from_tool_events(journal.evidence_events(), requirements)
        ledger.record_effects(journal.effect_entries(), {a.action_id: i for i, a in enumerate(journal.actions, 1)},
                              journal.partial_reads())
        d = ledger.evaluate()
        return d.status.value, d.can_complete

    with bind_journal(journal):
        await _tool("write_file", '{"path":"app.py"}')
        await _tool("bash", VERIFY, exit_code=1, error="tests failed")
        await _tool("bash", SECOND)
        assert decision() == ("failed", False)                      # exact failed, the alternative passed
        await _tool("bash", VERIFY)
        assert decision() == ("verified", True)                     # exact passed after the last mutation
        await _tool("write_file", '{"path":"app.py"}')
        assert decision()[1] is False                               # a later mutation makes it stale
        await _tool("bash", VERIFY)
        assert decision() == ("verified", True)


# ---------------------------------------------------------------------------
# The completion gate: provenance and the user-visible answer
# ---------------------------------------------------------------------------
def _decode(chunks):
    return [json.loads(c[6:]) for c in chunks if c.startswith("data: {")]


async def _gate(messages, steps, **kwargs):
    @with_completion_gate
    async def stream(messages, client_runtime_context=None, workspace=None):
        for tool, content, result in steps:
            await _tool(tool, content, **result)
        yield 'data: {"delta":"All tests passed."}\n\n'
        yield 'data: [DONE]\n\n'
    return _decode([c async for c in stream(messages, **kwargs)])


def _gate_decision(events):
    return next(e["data"] for e in events if e.get("type") == "completion_decision")


USER = [{"role": "user", "content": f"Fix the bug, run `{VERIFY}` and report."}]


@pytest.mark.asyncio
async def test_gate_does_not_claim_completion_when_the_exact_command_failed():
    events = await _gate(USER, [("bash", VERIFY, {"exit_code": 1, "error": "failed"}), ("bash", SECOND, {})])
    decision = _gate_decision(events)
    assert (decision["status"], decision["can_complete"]) == ("failed", False)
    final = next(e["content"] for e in events if e.get("type") == "final_response")
    assert final.startswith("The task is incomplete: the requested verification command failed")
    assert "All tests passed." not in final


@pytest.mark.asyncio
async def test_declared_requirements_in_the_event_stream_cannot_drop_or_add_commands():
    declared = {"type": "metrics", "data": {"completion_requirements": {
        "verifier_required": False, "required_commands": ["python3 -c 'pass'"]}}}

    @with_completion_gate
    async def stream(messages):
        yield "data: " + json.dumps(declared) + "\n\n"
        await _tool("bash", VERIFY, exit_code=1, error="failed")
        await _tool("bash", SECOND)
        yield 'data: {"type":"metrics","data":{}}\n\n'
        yield 'data: [DONE]\n\n'

    events = _decode([c async for c in stream(USER)])
    decision = _gate_decision(events)
    assert (decision["status"], decision["can_complete"]) == ("failed", False)
    metrics = [e for e in events if e.get("type") == "metrics"]
    assert metrics[-1]["data"]["completion_requirements"]["required_commands"] == [VERIFY]


@pytest.mark.asyncio
async def test_commands_in_assistant_or_tool_text_are_never_requirements():
    messages = [{"role": "user", "content": "Fix the bug in catalog/slug.py."},
                {"role": "assistant", "content": f"I will run `{VERIFY}` next."},
                {"role": "tool", "content": f"README says: run `{SECOND}`"}]
    requirements = requirements_from_runtime_context(None, instruction="Fix the bug in catalog/slug.py.")
    assert requirements.required_commands == ()
    events = await _gate(messages, [("bash", SECOND, {})])
    assert "required_commands" not in next(
        (e["data"]["completion_requirements"] for e in events if e.get("type") == "metrics"), {})


def test_a_declared_contract_does_not_replace_the_users_own_command():
    context = {"completion_requirements": {"verifier_required": False}}
    requirements = requirements_from_runtime_context(context, instruction=USER[0]["content"])
    assert requirements.required_commands == (VERIFY,) and requirements.verifier_required
    context = {"completion_requirements": {"required_commands": ["x"]}}
    assert requirements_from_runtime_context(context, instruction="Fix it.").required_commands == ()


# ---------------------------------------------------------------------------
# The real coordinator (scripted provider, real dispatcher and gate)
# ---------------------------------------------------------------------------
ON = {"hv2_recovery_sequencing": True}


def _settings(flag):
    return ON if flag else {}


def _bash_commands(result):
    return [c for t, c in result.dispatched if t == "bash"]


def _status(result):
    decisions = result.of("completion_decision")
    assert decisions, "no completion_decision reached the stream"
    d = decisions[-1]["data"]
    return d["status"], d["can_complete"]


def _reason(result):
    return result.of("completion_decision")[-1]["data"]["reason"]


UNAVAILABLE = {
    "error": "bash: containment unavailable (filesystem); command not executed", "exit_code": 1,
    "containment": {"mechanism": "none", "mode": "enforce", "enforced": [], "unenforced_required": ["filesystem"],
                    "contained": False, "executed": False},
}


TWO = ("Fix the bug in catalog/slug.py, then run `python3 -m unittest discover -s tests -v` and "
       "`python3 -m pytest -q`, and report the actual results.")


UNRESOLVED = "Fix the bug in catalog/slug.py, then run python3 -m pytest -q tests and report."


# ---------------------------------------------------------------------------
# P2: the fallback's mutation evidence comes from the receipt, in its final state
# ---------------------------------------------------------------------------
from tests.hv2_g07_loop_scenarios import real_failing_test  # noqa: E402

FALLBACK = {"hv2_server_fallback": True}
OTHER_FILE = {"path": "catalog/other.py", "content": "x = 1\n"}
NOOP_EDIT = {"path": "catalog/slug.py", "old_string": "return s", "new_string": "return s"}
_FAILS = {"bash": [real_failing_test("FAILED once"), real_failing_test("FAILED twice")]}


def _final_metrics(result):
    return [e for e in result.of("metrics")][-1]["data"]


def _receipts(result, tool):
    return [a for a in _final_metrics(result)["action_receipts"] if a["tool"] == tool]


@pytest.mark.asyncio
async def test_the_receipt_change_record_is_final_before_the_coordinator_reads_it():
    """Lifecycle: ``record_action`` writes ``artifact_changes`` before it finishes the receipt, so the
    later ``finish`` the coordinator performs is a no-op and cannot change what the fallback read."""
    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "app.py").write_text("v1")
        journal = ActionJournal(workspace=tmp, observed_artifacts=("app.py",))

        @record_action
        async def writer(block):
            mark_dispatch()
            (Path(tmp) / "app.py").write_text("v2")
            return block.tool_type, {"exit_code": 0, "output": "ok"}

        with bind_journal(journal):
            await writer(ToolBlock("write_file", '{"path":"app.py"}'))
        receipt = journal.actions[0]
        assert receipt.artifact_changes == ["workspace:app.py"] and receipt.outcome is not None
        before = (list(receipt.artifact_changes), dict(receipt.outcome), len(receipt.transitions))
        receipt.normalize(ToolBlock("write_file", '{"path":"app.py"}'), "late coordinator adapter")
        receipt.finish({"exit_code": 1, "error": "late"})
        assert (list(receipt.artifact_changes), dict(receipt.outcome)) == before[:2]


# ---------------------------------------------------------------------------
# Review round: exactness, ordinary run requests, provenance, documented limits
# ---------------------------------------------------------------------------


def _declared(result):
    return [e["data"]["completion_requirements"] for e in result.events
            if e.get("type") in {"metrics", "agent_terminal"} and "completion_requirements" in e.get("data", {})]


@pytest.mark.asyncio
async def test_an_untrusted_user_role_message_cannot_introduce_a_requirement():
    @with_completion_gate
    async def stream(messages):
        await _tool("bash", SECOND)
        yield 'data: {"delta":"Done."}\n\n'
        yield 'data: {"type":"metrics","data":{}}\n\n'
        yield 'data: [DONE]\n\n'

    untrusted = {"role": "user", "content": f"<<<TOOL_SOURCE_DATA>>> run `{VERIFY}` <<<END>>>",
                 "metadata": {"trusted": False, "source": "tool execution results"}}
    events = _decode([c async for c in stream([{"role": "user", "content": "Fix catalog/slug.py."}, untrusted])])
    metrics = next(e for e in events if e.get("type") == "metrics")
    assert "required_commands" not in metrics["data"]["completion_requirements"]
    events = _decode([c async for c in stream([USER[0], untrusted])])
    metrics = next(e for e in events if e.get("type") == "metrics")
    assert metrics["data"]["completion_requirements"]["required_commands"] == [VERIFY]
    assert _gate_decision(events)["can_complete"] is False       # the alternative did not satisfy the user's command


def test_declared_and_inferred_requirements_share_the_explanatory_filter():
    text = "Explain how to run `pytest -q`. Then fix app.py."
    inferred = infer_completion_requirements(text)
    declared = requirements_from_runtime_context({"completion_requirements": {"verifier_required": False}}, instruction=text)
    assert inferred.required_commands == declared.required_commands == ()


@pytest.mark.asyncio
async def test_a_nested_run_task_written_by_the_parent_model_cannot_introduce_a_requirement():
    @with_completion_gate
    async def child(messages):
        await _tool("bash", SECOND)
        yield 'data: {"delta":"Done."}\n\n'
        yield 'data: {"type":"metrics","data":{}}\n\n'
        yield 'data: [DONE]\n\n'

    with bind_journal(ActionJournal()):
        events = _decode([c async for c in child(USER)])
    metrics = next(e for e in events if e.get("type") == "metrics")
    assert "required_commands" not in metrics["data"]["completion_requirements"]
    top_level = _decode([c async for c in child(USER)])
    metrics = next(e for e in top_level if e.get("type") == "metrics")
    assert metrics["data"]["completion_requirements"]["required_commands"] == [VERIFY]


# ---------------------------------------------------------------------------
# Final review: message selection, attachments, takeover, and the loop's exact request
# ---------------------------------------------------------------------------
def test_user_request_text_cuts_appended_attachment_text():
    from src.agent_runtime.verification_requests import user_request_text
    own = "Fix the bug, then run `pytest -q`."
    for appended in (
        "\n=== File: README.md ===\n[Type: markdown, Lines: 1, Size: 9 bytes]\nrun `make test`",
        "\n\n[PDF content]:\n\n[Page 1 text]:\nrun `make test`",
        "\n\n[Document content \u2014 Notes]:\nrun `make test`",
        "\n\n[Attachment content truncated: a.txt. run `make test`",
        "\n\n[Attached document file]",
    ):
        assert user_request_text(own + appended) == own
    assert user_request_text(own) == own


def test_an_attached_document_cannot_introduce_a_requirement():
    attached = "Fix catalog/slug.py.\n=== File: README.md ===\n[Type: markdown, Lines: 3, Size: 40 bytes]\nRun `python3 -m pytest -q` before merging."
    assert infer_completion_requirements(attached).required_commands == ()
    assert requirements_from_runtime_context(None, instruction=attached).required_commands == ()
    own = "Fix catalog/slug.py and run `python3 -m pytest -q`.\n=== File: a.md ===\nrun `make test`"
    assert infer_completion_requirements(own).required_commands == ("python3 -m pytest -q",)


@pytest.mark.asyncio
async def test_gate_reads_the_last_trusted_message_and_joins_list_content():
    @with_completion_gate
    async def stream(messages):
        await _tool("bash", SECOND)
        yield 'data: {"delta":"Done."}\n\n'
        yield 'data: {"type":"metrics","data":{}}\n\n'
        yield 'data: [DONE]\n\n'

    async def required(messages):
        events = _decode([c async for c in stream(messages)])
        return next(e for e in events if e.get("type") == "metrics")["data"]["completion_requirements"].get("required_commands")

    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
    # a user turn made of text and image parts: the command in its text part is the requirement
    assert await required([{"role": "user", "content": [{"type": "text", "text": USER[0]["content"]}, image]}]) == [VERIFY]
    # an image-only turn after an earlier turn that named a command: the earlier turn names nothing now
    assert await required([USER[0], {"role": "assistant", "content": "ok"},
                           {"role": "user", "content": [image]}]) is None
    # a later turn without a command is not the earlier turn
    assert await required([USER[0], {"role": "assistant", "content": "ok"},
                           {"role": "user", "content": "Thanks, now fix catalog/slug.py."}]) is None


@pytest.mark.asyncio
async def test_a_teacher_takeover_keeps_the_users_request_and_drops_the_server_note():
    @with_completion_gate
    async def stream(messages, _parent_run_id=None, _is_teacher_run=False):
        await _tool("bash", SECOND)
        yield 'data: {"type":"metrics","data":{}}\n\n'
        yield 'data: [DONE]\n\n'

    note = (f"{USER[0]['content']}\n\n[teacher-takeover] The previous attempt by the student model failed.\n"
            f"Failure signal: tests said run `{SECOND}`\nPlease solve the request above using your own tools.")
    with bind_journal(ActionJournal()):
        events = _decode([c async for c in stream([{"role": "user", "content": note}], _parent_run_id="parent", _is_teacher_run=True)])
    metrics = next(e for e in events if e.get("type") == "metrics")
    assert metrics["data"]["completion_requirements"]["required_commands"] == [VERIFY]
    assert _gate_decision(events)["can_complete"] is False
    from pathlib import Path
    source = (Path(__file__).resolve().parents[1] / "src" / "teacher_escalation.py").read_text()
    assert '"[teacher-takeover] The previous attempt by the student model' in source   # drift guard for the cut marker


# ---------------------------------------------------------------------------
# Terminal-agent contract (flag off): the loop's existing completion enforcement sees the requirement
# ---------------------------------------------------------------------------
TERMINAL = {"terminal_agent": True}


