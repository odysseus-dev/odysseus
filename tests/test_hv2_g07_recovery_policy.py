"""Gate 07: unit tests for the pure recovery policy (no loop, no I/O)."""
import ast
from pathlib import Path

import pytest

from src.agent_runtime import recovery_policy as rp
from src.agent_runtime.recovery_policy import (
    ActionKind, NegativeResultState, RecoveryFlags, ResultClass, classify_record, next_failure_streak,
    next_failure_streak_classified, observe_negative_round, output_digest, runs_exact_verification,
    shell_command_of,
)
from src.agent_evidence import command_is_test
from src.tool_capabilities import tool_result_is_successful


class _Block:
    def __init__(self, tool_type, content):
        self.tool_type = tool_type
        self.content = content


def _real_fail(**over):
    base = {"output": "FAIL: x", "exit_code": 1, "containment": {"executed": True},
            "teardown": {"dead": True}, "output_truncated": False}
    base.update(over)
    return base


def _classify(result, tool="bash", content="python3 -m unittest discover -s tests"):
    return classify_record(tool, content, result, is_success=tool_result_is_successful,
                           is_test_command=command_is_test)


def test_flags_default_off_and_require_the_boolean_true():
    assert RecoveryFlags.read(lambda key, default=None: default) == RecoveryFlags()
    for value in ("true", 1, "1", "yes", None, [True]):
        assert not RecoveryFlags.read(lambda key, default=None, v=value: v).any_enabled
    flags = RecoveryFlags.read(lambda key, default=None: key == "hv2_recovery_sequencing")
    assert flags.sequencing and not flags.negative_results and not flags.server_fallback
    assert RecoveryFlags.read(lambda key, default=None: (_ for _ in ()).throw(RuntimeError())) == RecoveryFlags()


@pytest.mark.parametrize("streak,outcomes,expected", [
    (0, [], 0), (3, [], 3),                          # nothing executed: unchanged
    (0, [False], 1), (1, [False, False], 2),         # all unsuccessful: +1
    (1, [True], 0), (4, [False, True], 0),           # any success: reset
])
def test_next_failure_streak(streak, outcomes, expected):
    assert next_failure_streak(streak, outcomes) == expected


@pytest.mark.parametrize("streak,classes,expected", [
    (2, [], 2),
    (2, [ResultClass.INFORMATIVE_NEGATIVE], 2),                           # neutral
    (2, [ResultClass.INFORMATIVE_NEGATIVE, ResultClass.FAILURE], 3),
    (2, [ResultClass.FAILURE], 3),
    (2, [ResultClass.SUCCESS, ResultClass.INFORMATIVE_NEGATIVE], 0),
])
def test_next_failure_streak_classified(streak, classes, expected):
    assert next_failure_streak_classified(streak, classes) == expected


def test_classification_accepts_only_a_completed_reaped_nonzero_test_run():
    assert _classify(_real_fail()) is ResultClass.INFORMATIVE_NEGATIVE
    assert _classify({"output": "OK", "exit_code": 0}) is ResultClass.SUCCESS
    for code in (2, 5, 125):
        assert _classify(_real_fail(exit_code=code)) is ResultClass.INFORMATIVE_NEGATIVE


@pytest.mark.parametrize("override", [
    {"exit_code": 0, "error": "x"}, {"exit_code": True}, {"exit_code": "1"},
    {"exit_code": 124}, {"exit_code": 126}, {"exit_code": 127}, {"exit_code": 130}, {"exit_code": 137},
    {"error": "x"}, {"error": ""}, {"blocked": True}, {"approval_required": True}, {"timed_out": True},
    {"failure_kind": "timeout"}, {"success": False}, {"policy": "exact_tool_approval"},
    {"containment": None}, {"containment": {"executed": False}}, {"containment": {}},
    {"teardown": None}, {"teardown": {"dead": False}}, {"teardown": {}},
    {"output": ""}, {"output": "(no output)"}, {"output": None}, {"output": 5},
])
def test_classification_fails_closed(override):
    assert _classify(_real_fail(**override)) is ResultClass.FAILURE


def test_success_semantics_are_exactly_the_existing_predicate():
    """The classifier adds no new notion of success: whatever the existing
    ``tool_result_is_successful`` accepts (including a result with no exit code)
    stays SUCCESS, so trust and completion semantics are unaffected."""
    for result in ({}, {"exit_code": None}, {"output": "x", "exit_code": 0}):
        assert tool_result_is_successful(result)
        assert _classify(result) is ResultClass.SUCCESS


@pytest.mark.parametrize("tool,content", [
    ("python", "python3 -m unittest"), ("host_shell", "python3 -m unittest"),
    ("bash", "cat missing.txt"), ("bash", ""), ("bash", None), ("edit_file", "x"),
])
def test_classification_is_limited_to_native_bash_test_commands(tool, content):
    assert _classify(_real_fail(), tool=tool, content=content) is ResultClass.FAILURE


@pytest.mark.parametrize("junk", [None, "FAILED", 3, [], object()])
def test_malformed_results_are_failures(junk):
    assert _classify(junk) is ResultClass.FAILURE


def test_classification_never_raises_on_hostile_callables():
    boom = lambda *_: (_ for _ in ()).throw(RuntimeError("boom"))
    assert classify_record("bash", "x", _real_fail(), is_success=boom, is_test_command=command_is_test) is ResultClass.FAILURE
    assert classify_record("bash", "x", _real_fail(), is_success=tool_result_is_successful, is_test_command=boom) is ResultClass.FAILURE


def test_output_digest_ignores_timings_addresses_and_temp_paths():
    a = "FAIL at /tmp/x1/a.py line 3\nRan 1 test in 0.002s 0xdeadbeef"
    b = "FAIL at /tmp/y2/a.py line 3\nRan 1 test in 1.7s 0xabc123"
    assert output_digest(a) == output_digest(b)
    assert output_digest(a) != output_digest("FAIL at line 4")


def _fold(state, *rounds, **kw):
    action = None
    for classes, mutation, text in rounds:
        state, action = observe_negative_round(state, classes, mutation_succeeded=mutation, negative_output=text, **kw)
    return state, action


NEG = ResultClass.INFORMATIVE_NEGATIVE


def test_cycle_limit_forces_final_on_the_sixth_informative_round_only():
    state = NegativeResultState()
    for index in range(5):
        state, action = observe_negative_round(state, [NEG], mutation_succeeded=False, negative_output=f"f{index}")
        assert action.kind is ActionKind.CONTINUE
    state, action = observe_negative_round(state, [NEG], mutation_succeeded=False, negative_output="f5")
    assert (action.kind, action.reason) == (ActionKind.FORCE_FINAL, "informative_negative_cycle_limit")


def test_rounds_with_a_plain_failure_do_not_count_as_negative_cycles():
    state, _ = _fold(NegativeResultState(), ([NEG, ResultClass.FAILURE], False, "a"))
    assert state.cycles == 0


def test_non_convergence_nudges_once_then_forces_final():
    state = NegativeResultState()
    seq = [([NEG], False, "same"), ([ResultClass.SUCCESS], True, ""), ([NEG], False, "same"),   # count 1
           ([ResultClass.SUCCESS], True, ""), ([NEG], False, "same")]                           # count 2 -> nudge
    state, action = _fold(state, *seq)
    assert (action.kind, action.reason) == (ActionKind.NUDGE, "non_converging_mutations")
    state, action = _fold(state, ([ResultClass.SUCCESS], True, ""), ([NEG], False, "same"))      # count 3
    assert (action.kind, action.reason) == (ActionKind.FORCE_FINAL, "non_converging_mutations")


def test_unchanged_output_without_any_mutation_is_not_non_convergence():
    state, action = _fold(NegativeResultState(), ([NEG], False, "same"), ([NEG], False, "same"), ([NEG], False, "same"))
    assert state.non_converging == 0 and action.kind is ActionKind.CONTINUE


def test_a_different_failure_resets_the_count():
    state, _ = _fold(NegativeResultState(), ([NEG], False, "a"), ([ResultClass.SUCCESS], True, ""), ([NEG], False, "a"))
    assert state.non_converging == 1
    state, _ = _fold(state, ([ResultClass.SUCCESS], True, ""), ([NEG], False, "b"))
    assert state.non_converging == 0


def test_shell_command_extraction_and_requested_verification_detection():
    assert shell_command_of(_Block("bash", " pytest -q ")) == "pytest -q"
    assert shell_command_of(_Block("host_shell", '{"command": "pytest -q"}')) == "pytest -q"
    for bad in (_Block("host_shell", "not json"), _Block("edit_file", "pytest"), _Block("host_shell", "[1]")):
        assert shell_command_of(bad) == ""
    blocks = [_Block("edit_file", "{}"), _Block("bash", "python3   -m unittest  discover")]
    assert runs_exact_verification(blocks, "python3 -m unittest discover")
    assert runs_exact_verification([_Block("host_shell", '{"command": "pytest  -q"}')], "pytest -q")


def test_a_different_validation_command_is_not_the_exact_requested_verification():
    # A generic validation command (even a recognised test runner) never stands in for the request.
    assert not runs_exact_verification([_Block("bash", "pytest")], "other")
    assert command_is_test("pytest -q") and not runs_exact_verification(
        [_Block("bash", "python3 -m pytest -q")], "python3 -m unittest discover -s tests -v")
    assert not runs_exact_verification([_Block("bash", "python3 -m unittest discover -s tests")],
                                       "python3 -m unittest discover -s tests -v")
    assert not runs_exact_verification([_Block("bash", "ls")], "pytest")
    assert not runs_exact_verification([], "pytest")
    assert not runs_exact_verification([_Block("bash", "pytest")], "")
    assert not runs_exact_verification([_Block("edit_file", "pytest")], "pytest")


def test_policy_module_is_pure():
    tree = ast.parse(Path(rp.__file__).read_text())
    imported = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    imported |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    forbidden = {"os", "socket", "subprocess", "asyncio", "time", "datetime", "random", "threading",
                 "requests", "httpx", "urllib", "pathlib", "shutil", "sqlite3", "logging"}
    assert not imported & forbidden, imported & forbidden
    assert not [n for n in tree.body if isinstance(n, ast.Assign) and isinstance(n.value, (ast.Dict, ast.List, ast.Set))]


# --- P2 (independent review): pending-action semantics of the pure state machine ---
def test_a_passing_test_ends_the_non_convergence_episode():
    state = NegativeResultState(non_converging=2, last_digest="d", mutations_since_negative=1)
    state, action = observe_negative_round(state, [ResultClass.SUCCESS], mutation_succeeded=False, test_passed=True)
    assert state.non_converging == 0 and state.last_digest == "" and action.kind is ActionKind.CONTINUE
    # Without the pass flag, the old count would have persisted and nudged again.
    state, action = observe_negative_round(
        NegativeResultState(non_converging=2, last_digest="d"), [ResultClass.SUCCESS], mutation_succeeded=False)
    assert action.kind is ActionKind.NUDGE


def test_a_passing_test_does_not_clear_the_hard_cycle_cap():
    state = NegativeResultState(cycles=6, non_converging=2)
    state, action = observe_negative_round(state, [ResultClass.SUCCESS], mutation_succeeded=False, test_passed=True)
    assert state.cycles == 6 and (action.kind, action.reason) == (ActionKind.FORCE_FINAL, "informative_negative_cycle_limit")


def test_the_nudge_is_not_marked_delivered_until_the_caller_says_so():
    from src.agent_runtime.recovery_policy import mark_nudge_delivered
    state = NegativeResultState(non_converging=1, last_digest=output_digest("same"), mutations_since_negative=1)
    state, action = observe_negative_round(state, [NEG], mutation_succeeded=False, negative_output="same")
    assert action.kind is ActionKind.NUDGE and state.nudged is False
    again, action = observe_negative_round(state, [ResultClass.SUCCESS], mutation_succeeded=False)
    assert action.kind is ActionKind.NUDGE                      # still derivable while the pattern holds
    delivered = mark_nudge_delivered(again)
    _, action = observe_negative_round(delivered, [ResultClass.SUCCESS], mutation_succeeded=False)
    assert action.kind is ActionKind.CONTINUE                   # exactly once


def test_a_changed_failure_withdraws_the_nudge():
    state = NegativeResultState(non_converging=2, last_digest=output_digest("same"))
    state, action = observe_negative_round(state, [NEG], mutation_succeeded=False, negative_output="different")
    assert state.non_converging == 0 and action.kind is ActionKind.CONTINUE


def test_passing_test_record_requires_a_recognised_test_command_that_succeeded():
    from src.agent_runtime.recovery_policy import is_passing_test_record
    ok = {"output": "OK", "exit_code": 0}
    kw = dict(is_success=lambda r: r.get("exit_code") == 0, is_test_command=command_is_test)
    assert is_passing_test_record("bash", "python3 -m pytest -q", ok, **kw)
    assert is_passing_test_record("host_shell", '{"command": "pytest -q"}', ok, **kw)
    assert not is_passing_test_record("bash", "ls", ok, **kw)
    assert not is_passing_test_record("bash", "pytest -q", {"exit_code": 1}, **kw)
    assert not is_passing_test_record("edit_file", "pytest -q", ok, **kw)
    assert not is_passing_test_record("bash", "pytest -q", ok, is_success=lambda r: 1 / 0, is_test_command=command_is_test)


def test_effective_failed_round_limit_changes_only_from_the_legacy_value_and_only_for_its_own_arm():
    from src.agent_runtime.recovery_policy import effective_failed_round_limit, recovery_evidence
    off, lim, neg = RecoveryFlags(), RecoveryFlags(failed_round_limit=True), RecoveryFlags(negative_results=True)
    assert effective_failed_round_limit(2, off) == 2
    assert effective_failed_round_limit(2, neg) == 2          # classification never changes the limit
    assert effective_failed_round_limit(2, lim) == 5
    assert effective_failed_round_limit(3, lim) == 3          # a client-declared limit is kept
    assert effective_failed_round_limit(8, lim) == 8
    evidence = recovery_evidence(neg, 2, NegativeResultState())
    assert evidence["hv2_recovery_limits"]["failed_rounds"] == 2 and "hv2_recovery_state" in evidence
    assert "hv2_recovery_state" not in recovery_evidence(lim, 2, NegativeResultState())
    assert RecoveryFlags(failed_round_limit=True).any_enabled


def test_generic_validation_is_only_the_stand_in_when_no_command_was_named():
    from src.agent_runtime.recovery_policy import runs_generic_validation
    assert runs_generic_validation([_Block("bash", "python3 -m pytest -q")], command_is_test)
    assert runs_generic_validation([_Block("host_shell", '{"command": "pytest -q"}')], command_is_test)
    assert not runs_generic_validation([_Block("bash", "ls")], command_is_test)
    assert not runs_generic_validation([_Block("edit_file", "pytest")], command_is_test)
    assert not runs_generic_validation([], command_is_test)
    assert not runs_generic_validation([_Block("bash", "pytest")], lambda _: 1 / 0)
