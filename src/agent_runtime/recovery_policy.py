"""Pure recovery-policy helpers for the agent coordinator (Harness V2 Gate 07).

Scope and limits
----------------
* No I/O, no clocks, no tasks and no module-level mutable state. Every function
  is a deterministic function of its arguments; the coordinator owns the
  per-turn state and passes it in.
* Nothing here grants, widens or redefines a tool permission, changes
  ``tool_result_is_successful`` or decides completion truth. Authorization,
  exact approvals, the effect log, the evidence ledger and the completion gate
  are untouched and remain the only authorities for those questions.
* Every behavioural policy is disabled by default. A setting is honoured only
  when it is the boolean ``True``; strings, numbers and ``None`` leave the
  legacy behaviour in place.

Settings (read once per request through the coordinator's ``get_setting``,
the same opt-in mechanism as ``agent_verifier_subagent``)::

    hv2_recovery_sequencing        record each executed tool round once, before any
                                   early ``continue``; keep the model's pending call
                                   when a verification is also required
    hv2_recovery_negative_results  informative negative results are budgeted, not
                                   counted as tool failure (see G07-C); does NOT change
                                   the failed-round limit
    hv2_recovery_failed_round_limit failed-round limit 5 instead of 2 for clients that
                                   did not declare a terminal agent (independent arm)
    hv2_server_fallback            server-authored forced-final explanation
    hv2_guard_advice               typed ad-hoc HTTP guard result and advice that names
                                   only tools the current turn actually offers
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, replace
from enum import Enum
from typing import Any, Callable, Iterable, Mapping

from .verification_requests import command_matches

SEQUENCING_SETTING = "hv2_recovery_sequencing"
NEGATIVE_RESULTS_SETTING = "hv2_recovery_negative_results"
FAILED_ROUND_LIMIT_SETTING = "hv2_recovery_failed_round_limit"
SERVER_FALLBACK_SETTING = "hv2_server_fallback"
GUARD_ADVICE_SETTING = "hv2_guard_advice"


@dataclass(frozen=True)
class RecoveryFlags:
    """Effective experiment flags for one request (immutable)."""

    sequencing: bool = False
    negative_results: bool = False
    server_fallback: bool = False
    guard_advice: bool = False
    failed_round_limit: bool = False

    @classmethod
    def read(cls, get_setting: Callable[..., Any]) -> "RecoveryFlags":
        """Read the flags with the repository's ``get_setting(key, default)`` signature."""

        def enabled(key: str) -> bool:
            try:
                return get_setting(key, False) is True
            except Exception:
                return False

        return cls(
            sequencing=enabled(SEQUENCING_SETTING),
            negative_results=enabled(NEGATIVE_RESULTS_SETTING),
            server_fallback=enabled(SERVER_FALLBACK_SETTING),
            guard_advice=enabled(GUARD_ADVICE_SETTING),
            failed_round_limit=enabled(FAILED_ROUND_LIMIT_SETTING),
        )

    @property
    def any_enabled(self) -> bool:
        return (self.sequencing or self.negative_results or self.server_fallback
                or self.guard_advice or self.failed_round_limit)

    def to_dict(self) -> dict[str, bool]:
        return {
            SEQUENCING_SETTING: self.sequencing,
            NEGATIVE_RESULTS_SETTING: self.negative_results,
            SERVER_FALLBACK_SETTING: self.server_fallback,
            GUARD_ADVICE_SETTING: self.guard_advice,
            FAILED_ROUND_LIMIT_SETTING: self.failed_round_limit,
        }


def next_failure_streak(streak: int, executed_outcomes: Iterable[bool]) -> int:
    """Advance the consecutive-failed-round streak for one completed tool round.

    ``executed_outcomes`` holds one boolean per tool result recorded for the
    round (``True`` = the result is successful under the coordinator's existing
    ``tool_result_is_successful``). The rules are:

    * no recorded result: nothing executed, so the streak is unchanged (an
      unexecuted round is neither a failure nor a success);
    * every recorded result unsuccessful: ``streak + 1``;
    * at least one recorded result successful: the streak resets to ``0``.

    Results the loop itself blocked (repeated identical calls) are recorded as
    unsuccessful results exactly as before, so ``consecutive_tool_failures``
    keeps stopping repeated blocked calls.
    """
    outcomes = tuple(bool(item) for item in executed_outcomes)
    if not outcomes:
        return streak
    if not any(outcomes):
        return streak + 1
    return 0


def is_pending_model_action(tool_blocks: Iterable[Any]) -> bool:
    """Whether the model proposed at least one tool call this round."""
    return any(True for _ in tool_blocks)


def shell_command_of(block: Any) -> str:
    """The shell command a ``bash``/``host_shell`` block would run, else ``""``.

    ``bash`` carries the bare command; ``host_shell`` carries JSON with a
    ``command`` field. Anything unparsable yields ``""`` (never a guess).
    """
    return shell_command_from(getattr(block, "tool_type", ""), getattr(block, "content", ""))


def shell_command_from(tool: Any, content: Any) -> str:
    """Same as :func:`shell_command_of` for a bare tool name and content string."""
    tool = str(tool or "")
    if tool == "bash":
        return str(content or "").strip()
    if tool == "host_shell":
        import json

        try:
            payload = json.loads(content or "")
        except (TypeError, ValueError):
            return ""
        if isinstance(payload, Mapping):
            return str(payload.get("command") or "").strip()
    return ""


def _normalized_command(text: Any) -> str:
    return " ".join(str(text or "").split())


def runs_generic_validation(tool_blocks: Iterable[Any], is_validation: Callable[[str], bool]) -> bool:
    """Whether a shell block in ``tool_blocks`` is accepted by the generic validation detector.

    Used only when the user named no exact command (the controller's command is an
    opaque fallback, not a request), so any recognised validation the model runs
    itself stands in for that fallback. With a named command, use
    :func:`runs_exact_verification`.
    """
    for block in tool_blocks:
        text = shell_command_of(block)
        if not text:
            continue
        try:
            if is_validation(text):
                return True
        except Exception:
            continue
    return False


def runs_exact_verification(tool_blocks: Iterable[Any], command: str) -> bool:
    """Whether a shell block in ``tool_blocks`` runs exactly the requested ``command``.

    The comparison is exact up to whitespace. A different command, even one the
    coordinator's generic detector recognises as validation (for example
    ``pytest -q`` when the user asked for ``python3 -m unittest discover``), is
    not the requested verification. An empty request never matches.
    """
    wanted = _normalized_command(command)
    if not wanted:
        return False
    # Same literal rule the completion gate applies to the executed command.
    return any(
        _normalized_command(shell_command_of(block)) == wanted
        or command_matches(shell_command_of(block), command)
        for block in tool_blocks
    )


# ---------------------------------------------------------------------------
# G07-C: conservative handling of informative negative results
# ---------------------------------------------------------------------------
#: Initial experimental thresholds from the architecture proposal. They are
#: hypotheses to be evaluated, not validated defaults. None of them raises a
#: global round, token or time budget.
NEGATIVE_RESULTS_FAILED_ROUND_LIMIT = 5
NEGATIVE_CYCLE_LIMIT = 6
NON_CONVERGING_MUTATION_LIMIT = 3

LEGACY_FAILED_ROUND_LIMIT = 2


def effective_failed_round_limit(legacy_limit: int, flags: "RecoveryFlags") -> int:
    """Failed-round limit in force for this request.

    Only the dedicated ``hv2_recovery_failed_round_limit`` arm changes it, and only
    from the legacy value 2 (returned solely for clients that did not declare a
    terminal agent); a client-declared limit (3..8) is kept as declared. Informative
    negative-result handling never changes it.
    """
    if flags.failed_round_limit and legacy_limit == LEGACY_FAILED_ROUND_LIMIT:
        return NEGATIVE_RESULTS_FAILED_ROUND_LIMIT
    return legacy_limit


def recovery_evidence(flags: "RecoveryFlags", legacy_failed_round_limit: int,
                      negative_state: "NegativeResultState | None" = None) -> dict[str, Any]:
    """Effective settings and thresholds of this request, for the run metrics."""
    evidence: dict[str, Any] = {
        "hv2_recovery_flags": flags.to_dict(),
        "hv2_recovery_limits": {
            "failed_rounds": effective_failed_round_limit(legacy_failed_round_limit, flags),
            "legacy_failed_rounds": legacy_failed_round_limit,
            "negative_cycles": NEGATIVE_CYCLE_LIMIT if flags.negative_results else None,
            "non_converging_mutations": NON_CONVERGING_MUTATION_LIMIT if flags.negative_results else None,
        },
    }
    if flags.negative_results and negative_state is not None:
        evidence["hv2_recovery_state"] = negative_state.to_dict()
    return evidence


# 124 is the timeout code; 126 and above are launch faults and fatal signals.
_NEGATIVE_EXIT_CODES = frozenset(code for code in range(1, 126) if code != 124)
_MUTATION_TOOLS = frozenset({"write_file", "edit_file", "apply_patch"})


class ResultClass(Enum):
    SUCCESS = "success"
    #: A native process ran to completion, was reaped and exited nonzero while
    #: running a recognized test command: the output is evidence about the work.
    INFORMATIVE_NEGATIVE = "informative_negative"
    #: Everything else that is not a success, including every case that cannot
    #: be positively proven informative. Counts toward the failed-round streak.
    FAILURE = "failure"


def _truthy_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def classify_record(
    tool_name: Any,
    content: Any,
    result: Any,
    *,
    is_success: Callable[[Any], bool],
    is_test_command: Callable[[str], bool],
) -> ResultClass:
    """Recovery-specific projection of one recorded tool result.

    This never feeds trust, taint or completion decisions and never changes
    ``tool_result_is_successful``; it only decides how the failed-round streak
    treats a result. It fails closed: ``INFORMATIVE_NEGATIVE`` requires positive
    evidence on every producer fact below, so a missing, malformed or forged
    field yields ``FAILURE`` (the legacy treatment).

    Required, all from the native ``bash`` producer's own completed-process
    return (``subprocess_tools._run_owned_command``):

    * the tool is ``bash`` and the command is a recognized test runner;
    * the result is a mapping with a plain-int ``exit_code`` in ``1..125`` (not
      the timeout code 124, not launch faults or signals);
    * no ``error``, ``blocked``, ``approval_required``, ``failure_kind``,
      ``timed_out`` or ``success is False`` marker: guard rejections, authority
      and policy denials, invalid arguments, timeouts and teardown faults all
      carry at least one of them;
    * ``containment.executed is True`` and ``teardown.dead is True``: the
      process really ran inside the boundary and was verified reaped;
    * non-empty ``output`` text.
    """
    try:
        if is_success(result):
            return ResultClass.SUCCESS
    except Exception:
        return ResultClass.FAILURE
    if tool_name != "bash" or not isinstance(result, Mapping) or not isinstance(content, str):
        return ResultClass.FAILURE
    try:
        if not is_test_command(content):
            return ResultClass.FAILURE
    except Exception:
        return ResultClass.FAILURE
    code = result.get("exit_code")
    if type(code) is not int or code not in _NEGATIVE_EXIT_CODES:
        return ResultClass.FAILURE
    for marker in ("error", "blocked", "approval_required", "failure_kind", "timed_out", "policy"):
        if marker in result and result[marker] not in (None, False, "", 0):
            return ResultClass.FAILURE
    if "error" in result or result.get("success") is False:
        return ResultClass.FAILURE
    containment = result.get("containment")
    teardown = result.get("teardown")
    if not (isinstance(containment, Mapping) and containment.get("executed") is True):
        return ResultClass.FAILURE
    if not (isinstance(teardown, Mapping) and teardown.get("dead") is True):
        return ResultClass.FAILURE
    output = result.get("output")
    if not _truthy_text(output) or output.strip() == "(no output)":
        return ResultClass.FAILURE
    return ResultClass.INFORMATIVE_NEGATIVE


def is_passing_test_record(
    tool_name: Any,
    content: Any,
    result: Any,
    *,
    is_success: Callable[[Any], bool],
    is_test_command: Callable[[str], bool],
) -> bool:
    """A recognized test command that ran and succeeded (the failing episode is over)."""
    command = shell_command_from(tool_name, content)
    if not command:
        return False
    try:
        return bool(is_test_command(command)) and bool(is_success(result))
    except Exception:
        return False


def is_mutation_success(tool_name: Any, succeeded: bool) -> bool:
    return bool(succeeded) and tool_name in _MUTATION_TOOLS


def next_failure_streak_classified(streak: int, classes: Iterable[ResultClass]) -> int:
    """Failed-round streak when informative negative results are budgeted separately.

    * no recorded result: unchanged;
    * any success: ``0``;
    * all unsuccessful and at least one is a plain ``FAILURE``: ``streak + 1``;
    * all unsuccessful and every one informative: unchanged (neutral: neither a
      tool failure nor a reset; the negative-cycle budget bounds it instead).
    """
    items = tuple(classes)
    if not items:
        return streak
    if any(item is ResultClass.SUCCESS for item in items):
        return 0
    if any(item is ResultClass.FAILURE for item in items):
        return streak + 1
    return streak


_VOLATILE_OUTPUT = (
    (re.compile(r"\b\d+(?:\.\d+)?\s*(?:ms|s|sec|secs|seconds)\b", re.I), "<t>"),
    (re.compile(r"0x[0-9a-f]+", re.I), "<addr>"),
    (re.compile(r"/tmp/\S+"), "<tmp>"),
    (re.compile(r"\s+"), " "),
)


def output_digest(text: Any) -> str:
    """Stable digest of a failing output, insensitive to timings and temp paths."""
    value = str(text or "")[:8000]
    for pattern, replacement in _VOLATILE_OUTPUT:
        value = pattern.sub(replacement, value)
    return hashlib.sha256(value.strip().encode("utf-8", "replace")).hexdigest()[:16]


@dataclass(frozen=True)
class NegativeResultState:
    cycles: int = 0                 # rounds whose only unsuccessful results were informative
    non_converging: int = 0         # consecutive unchanged failing outputs separated by a mutation
    last_digest: str = ""
    mutations_since_negative: int = 0
    nudged: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {"negative_cycles": self.cycles, "non_converging_mutations": self.non_converging,
                "nudged": self.nudged,
                "limits": {"negative_cycles": NEGATIVE_CYCLE_LIMIT,
                           "non_converging_mutations": NON_CONVERGING_MUTATION_LIMIT}}


class ActionKind(Enum):
    CONTINUE = "continue"
    NUDGE = "nudge"
    FORCE_FINAL = "force_final"


@dataclass(frozen=True)
class RecoveryAction:
    kind: ActionKind = ActionKind.CONTINUE
    reason: str = ""


def observe_negative_round(
    state: NegativeResultState,
    classes: Iterable[ResultClass],
    *,
    mutation_succeeded: bool,
    negative_output: str = "",
    test_passed: bool = False,
    cycle_limit: int = NEGATIVE_CYCLE_LIMIT,
    non_converging_limit: int = NON_CONVERGING_MUTATION_LIMIT,
) -> tuple[NegativeResultState, RecoveryAction]:
    """Fold one completed tool round into the negative-result budget (pure).

    A *cycle* is a round whose unsuccessful results are all informative. The
    *non-converging* count rises when the same failing output (by
    ``output_digest``) reappears after at least one successful mutation, and
    resets when the failure changes or a recognized test run passes
    (``test_passed``): the failing episode is over.

    Semantics of the returned action (Gate 07 review, P2):

    * It is re-derived from the persisted state on every executed round and
      describes that round. The caller replaces any earlier pending action with
      it, so an action computed before an early ``continue`` can never outlive
      later evidence that contradicts it.
    * The cumulative cycle cap is a hard limit: it stays derived from the
      persisted count and is never cleared by a later success.
    * The nudge is not marked delivered here. The caller marks it with
      :func:`mark_nudge_delivered` when it actually emits it, so a nudge that was
      postponed is neither lost nor shown stale.
    """
    items = tuple(classes)
    has_negative = any(item is ResultClass.INFORMATIVE_NEGATIVE for item in items)
    has_failure = any(item is ResultClass.FAILURE for item in items)
    cycles = state.cycles + (1 if has_negative and not has_failure else 0)
    non_converging = state.non_converging
    last_digest = state.last_digest
    mutations = state.mutations_since_negative
    if test_passed and not has_negative:
        non_converging = 0
        last_digest = ""
        mutations = 0
    elif has_negative:
        digest = output_digest(negative_output)
        if digest != last_digest:
            non_converging = 0
        elif mutations > 0 or mutation_succeeded:
            non_converging += 1
        last_digest = digest
        mutations = 0
    elif mutation_succeeded:
        mutations += 1
    state = replace(state, cycles=cycles, non_converging=non_converging,
                    last_digest=last_digest, mutations_since_negative=mutations)
    if cycles >= cycle_limit:
        return state, RecoveryAction(ActionKind.FORCE_FINAL, "informative_negative_cycle_limit")
    if non_converging >= non_converging_limit:
        return state, RecoveryAction(ActionKind.FORCE_FINAL, "non_converging_mutations")
    if non_converging >= non_converging_limit - 1 and non_converging > 0 and not state.nudged:
        return state, RecoveryAction(ActionKind.NUDGE, "non_converging_mutations")
    return state, RecoveryAction()


def mark_nudge_delivered(state: NegativeResultState) -> NegativeResultState:
    """Record that the one non-convergence nudge was actually emitted."""
    return replace(state, nudged=True)


# ---------------------------------------------------------------------------
# G07-D: typed guard result, advice from the current offer, server fallback
# ---------------------------------------------------------------------------
#: ``failure_kind`` of a rejected ad-hoc HTTP call. Deliberately not ``*_denied``:
#: the effect and journal layers read that suffix as an authorization denial and
#: this guard changes no authorization.
ADHOC_HTTP_GUARD_KIND = "adhoc_http_guard"

_WEB_ALTERNATIVES = (
    ("pdf_extract", "pdf_extract for online PDFs"),
    ("web_fetch", "web_fetch for a concrete page"),
    ("web_search", "web_search for discovery"),
)


def adhoc_http_guard_message(tool: str, offered: Iterable[str] | None) -> str | None:
    """Guard rejection text that names only tools this turn can actually call.

    ``offered`` is the effective offered tool set of the turn (the turn
    contract's), or ``None`` when the turn has no contract; in that case the
    caller keeps its legacy text (``None`` is returned) because the offer is not
    knowable here. The message never recommends a tool outside ``offered`` and
    never changes what is granted.
    """
    if offered is None:
        return None
    names = {str(item) for item in offered}
    available = [text for name, text in _WEB_ALTERNATIVES if name in names]
    head = f"{tool}: ad-hoc HTTP access is disabled."
    if available:
        if len(available) == 1:
            options = available[0]
        else:
            options = ", ".join(available[:-1]) + " or " + available[-1]
        return (
            f"{head} Use {options}. Do not retry the same request from {tool}."
        )
    return (
        f"{head} No web or PDF tool is available in this turn, so do not retry the "
        "download or request. Continue with local files only, or tell the user that "
        "network access is unavailable."
    )


@dataclass(frozen=True)
class FallbackFacts:
    """Observed runtime facts for a server-authored forced-final explanation."""

    attempted: int = 0
    succeeded: int = 0
    failed: int = 0
    #: Calls that ran but whose result carried no usable success signal.
    status_unknown: int = 0
    not_executed: int = 0
    #: File-change calls (write/edit/patch) that reported success, split by the
    #: strength of the evidence that a file really changed:
    #: ``observed`` = the run-owned receipt recorded a changed artifact version;
    #: ``no_change`` = the receipt recorded a version check and nothing changed
    #: (a no-op); ``unverified`` = no change record exists for the call.
    file_changes_observed: int = 0
    file_changes_no_change: int = 0
    file_changes_unverified: int = 0
    last_failure_tool: str = ""
    last_failure_detail: str = ""
    stop_reason: str = ""
    #: False when the recorded counts could not be reconciled with the loop's
    #: own tool events; the text then makes no claim about how many calls ran.
    counts_known: bool = True


_FILE_CHANGE_TOOLS = frozenset({"write_file", "edit_file", "apply_patch"})


def _first_line(value: Any, limit: int = 200) -> str:
    text = str(value or "").strip()
    line = text.splitlines()[0].strip() if text else ""
    return line[: limit - 3] + "..." if len(line) > limit else line


def _reported_success(event: Mapping[str, Any]) -> bool | None:
    """Whether the call reported success (``True``/``False``), or ``None`` if it did not say.

    The coordinator supplies ``reported_success`` computed with its own
    ``tool_result_is_successful``. Without it, only an explicit integer exit
    code decides; a missing code with no error is unknown, never success.
    """
    explicit = event.get("reported_success")
    if isinstance(explicit, bool):
        return explicit and not event.get("blocked")
    if event.get("blocked") or event.get("error"):
        return False
    code = event.get("exit_code")
    if type(code) is int:
        return code == 0
    return None


def fallback_facts_from_events(
    tool_events: Iterable[Mapping[str, Any]],
    *,
    stop_reason: str = "",
    counts_known: bool = True,
) -> FallbackFacts:
    """Fold the loop's observed call records into counts (pure, no I/O).

    A call counts as *attempted* only when the dispatcher reports
    ``execution_attempted``; blocked or never-executed calls are counted
    separately and are never reported as executed. A file change is claimed as
    *observed* only from the run's own change record (``artifact_changes``, the
    journal's before/after artifact versions), never from the tool name and a
    successful status alone.
    """
    attempted = succeeded = failed = unknown = not_executed = 0
    observed = no_change = unverified = 0
    last_tool = last_detail = ""
    for event in tool_events:
        if not isinstance(event, Mapping):
            continue
        tool = str(event.get("tool") or "")
        if event.get("execution_attempted") is not True:
            not_executed += 1
            continue
        attempted += 1
        status = _reported_success(event)
        if status is None:
            unknown += 1
        elif status:
            succeeded += 1
            if tool in _FILE_CHANGE_TOOLS:
                changes = event.get("artifact_changes")
                if isinstance(changes, (list, tuple)) and changes:
                    observed += 1
                elif isinstance(changes, (list, tuple)):
                    no_change += 1
                else:
                    unverified += 1
        else:
            failed += 1
            last_tool = tool
            last_detail = _first_line(event.get("error") or event.get("output"))
    return FallbackFacts(
        attempted=attempted, succeeded=succeeded, failed=failed, status_unknown=unknown,
        not_executed=not_executed, file_changes_observed=observed,
        file_changes_no_change=no_change, file_changes_unverified=unverified,
        last_failure_tool=last_tool, last_failure_detail=last_detail,
        stop_reason=stop_reason, counts_known=counts_known,
    )


_STOP_REASON_TEXT = (
    ("consecutive_tool_failures", "repeated tool failures"),
    ("informative_negative_cycle_limit", "the limit on repeated failing test runs was reached"),
    ("non_converging_mutations", "the same failure repeated after several changes"),
)


def server_fallback_text(facts: FallbackFacts) -> str:
    """Accurate, server-authored explanation for a forced final with no model answer.

    Every sentence is derived from ``facts``; nothing is said about searches,
    edits, tests or outcomes that the facts do not show.
    """
    lines = ["The run ended without a final answer from the model."]
    if facts.stop_reason:
        reason = dict(_STOP_REASON_TEXT).get(facts.stop_reason, facts.stop_reason.replace("_", " "))
        lines.append(f"Tool use was stopped because of {reason}.")
    if not facts.counts_known:
        lines.append("The number of tool calls that ran could not be confirmed for this run.")
    else:
        if facts.attempted:
            line = (
                f"{facts.attempted} tool call(s) ran: {facts.succeeded} reported success and "
                f"{facts.failed} failed"
            )
            if facts.status_unknown:
                line += f", and {facts.status_unknown} gave no success status"
            lines.append(line + ".")
        else:
            lines.append("No tool call ran.")
        if facts.not_executed:
            lines.append(f"{facts.not_executed} call(s) were blocked or not executed.")
        if facts.file_changes_observed:
            lines.append(
                f"{facts.file_changes_observed} file change(s) were recorded by the run's change record."
            )
        if facts.file_changes_no_change:
            lines.append(
                f"{facts.file_changes_no_change} file-change call(s) reported success but the run "
                "recorded no change to the file."
            )
        if facts.file_changes_unverified:
            lines.append(
                f"{facts.file_changes_unverified} file-change call(s) reported success, but no change "
                "record exists, so a change to the file is not confirmed."
            )
        if facts.last_failure_tool:
            detail = f": {facts.last_failure_detail}" if facts.last_failure_detail else "."
            lines.append(f"The last failing call was {facts.last_failure_tool}{detail}")
    lines.append("Nothing beyond the above is confirmed. Tell me which part to continue.")
    return "\n".join(lines)
