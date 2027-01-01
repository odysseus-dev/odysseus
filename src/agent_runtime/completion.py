"""One presentation gate between agent execution and externally visible prose.

Tool, progress and interaction events stay live. Answer deltas are held until
the generator unwinds so a later replacement cannot conceal an earlier false
claim. This consumes no provider calls. Cancellation closes the inner generator
under the same journal/turn authority; it never emits a successful terminal event.
"""
from __future__ import annotations

from contextlib import aclosing, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import replace
from functools import wraps
from inspect import signature
import json
import re
from time import perf_counter
from typing import TYPE_CHECKING, Any

from src.agent_evidence import (
    CompletionDecision, CompletionStatus, EvidenceKind, EvidenceLedger,
    requirements_from_runtime_context, _execution_obligation, _unquoted_statements,
    _ARTIFACT_PATH, resource_confirmation,
)
from backend.agent.reply_wording import describes_the_reply
from src.model_profiles import tool_schema_profile
from .authority import active_request_authority
from .effect_log import EffectLog
from .invocation import ExecutionInvocation, InvocationBudget, bind_invocation
from .journal import ActionJournal, current_journal
from .provider_error import OUTPUT_LIMIT_MESSAGE, parse_provider_failure

if TYPE_CHECKING:
    from .invocation_holder import ExecutionInvocationHolder


_TAKEOVER_EFFECTS: ContextVar[dict[str, Any] | None] = ContextVar('takeover_effects', default=None)


@contextmanager
def bind_takeover_effects(parent_run_id: str | None, effects: Any):
    """Hold a strong reference to parent effects during deferred handoff."""
    if not parent_run_id or effects is None:
        yield
        return
    current = _TAKEOVER_EFFECTS.get()
    updated = dict(current) if current else {}
    updated[parent_run_id] = effects
    token = _TAKEOVER_EFFECTS.set(updated)
    try:
        yield
    finally:
        _TAKEOVER_EFFECTS.reset(token)


def get_takeover_effects(parent_run_id: str | None) -> Any:
    """Return the active deferred handoff EffectLog matching parent_run_id."""
    if not parent_run_id:
        return None
    effects_map = _TAKEOVER_EFFECTS.get()
    return effects_map.get(parent_run_id) if effects_map else None


def _ledger(journal: ActionJournal, requirements) -> EvidenceLedger:
    """The single evidence view used for the decision and the prose filter."""
    events = journal.evidence_events()
    ledger = EvidenceLedger.from_tool_events(events, requirements)
    ledger.record_refused_calls(journal.refused_calls)
    from .authority import active_request_authority

    authority = active_request_authority()
    if authority is not None:
        ledger.record_resource_commits(events, owner=authority.owner, session_id=authority.session_id,
                                       project_id=authority.project_id, check_scope=True)
    ledger.record_effects(journal.effect_entries(),
                          journal.evidence_order(),
                          journal.partial_reads())
    return ledger


_TEST_CLAIM = re.compile(
    r'\b(?:(?:all\s+)?(?:tests?|checks?|verification|suite)\s+(?:have\s+|has\s+|now\s+|are\s+|is\s+)*(?:passed|passing|successful|green)|'
    r'(?:passed|passing)\s+(?:all\s+)?(?:the\s+)?tests?|\d+\s+passed)\b', re.I)
_TEST_STATUS_CLAIM = re.compile(
    r'\b(?:tests?|pytest|unittest|test suite|checks?|verification)\s*[:—-]?\s*'
    r'(?:all\s+|have\s+|has\s+|now\s+|are\s+|is\s+|ran\s+)*'
    r'(?:pass(?:ed|ing)?|succeeded|successful(?:ly)?|green)\b|'
    r'\b(?:zero|no|0)\s+(?:test\s+)?failures\b', re.I)
_EXECUTION_CLAIM = re.compile(
    r'\b(?:(?:I|we|I\'ve|we\'ve|and)\s+(?:have\s+)?(?:successfully\s+)?(?:ran|called(?=\s+`?[\w-]+_[\w-]+)|executed|tested|verified|created|added|updated|edited|modified|wrote|saved|stored|fixed|completed|sent|deleted|submitted|published|deployed|configured|uploaded)|'
    rf'(?:file|artifact|document|note|memory|command|script|service|server|email|message|record|resource|{_ARTIFACT_PATH})\s+(?:was\s+|has\s+been\s+|is\s+)?(?:successfully\s+)?(?:created|added|updated|edited|written|saved|stored|executed|started|sent|deleted|submitted|published|deployed|configured)|'
    r'(?:successfully\s+)(?:ran|executed|created|added|updated|edited|saved|stored|completed|sent|deleted|submitted|published|deployed)|'
    r'(?:the\s+)?(?:remote\s+)?(?:operation|request|call|mutation|action)\s+(?:was\s+|has\s+)?(?:successfully\s+)?(?:completed|succeeded|finished))\b', re.I)
_UNATTESTED_TEST_METRIC = re.compile(
    r'\b\d+\s+(?:(?:unit|integration)\s+)?tests?\s+pass(?:ed|ing)?\b|'
    r'\b\d+\s+passed\b|\b\d+(?:\.\d+)?%\s+(?:test\s+)?coverage\b', re.I)
_UNBOUNDED_SUCCESS = re.compile(
    r'\b(?:everything|all\s+(?:bugs|issues))\s+(?:is\s+|are\s+|has\s+been\s+)?'
    r'(?:fixed|resolved|working)\b', re.I)
_MUTATION_CLAIM = re.compile(
    r'\b(?:created|added|updated|edited|modified|wrote|written|saved|stored|fixed|sent|deleted|submitted|published|deployed|configured|uploaded)\b', re.I)
_TEST_IDENTITY = re.compile(r'\b(?:pytest|unittest)\b', re.I)
_TEST_SUBJECT = re.compile(r'\b(?:tests?|test suite|pytest|unittest|checks?|verification)\b', re.I)
_CLAIM_PATH = re.compile(_ARTIFACT_PATH)
_CLAIM_RESOURCE = re.compile(r'\b(document|note|memory)\b', re.I)
_BARE_SUCCESS = re.compile(r'^\s*(?:done|completed|success|all done|all set|fixed)[.!]?\s*$', re.I)
_BARE_RESOURCE_ACK = re.compile(r'(?:added|created|updated|edited|modified|saved|stored)[.!]?', re.I)
_NON_REPORT_SCOPE = re.compile(
    r'^\s*(?:if|unless|suppose|imagine|hypothetically|for\s+(?:example|instance))\b|'
    r'\b(?:if|when|whenever|unless|until)\b|'
    r'\b(?:can|could|may|might|should|would|will|must)\b|'
    r'\b(?:says?|said|states?|stated|example)\b', re.I)


_SELF_REPORT = re.compile(r"\s*(?:I|I've|successfully)\b", re.I)


def _current_run_claims(statement: str, original: str, *, execution_required: bool,
                        conversational: bool = False) -> list[tuple[str, str, str]]:
    """Classify asserted execution, separately from the turn's obligation.

    Past actions and current result/status predicates are reports. Conditional,
    modal, attributed and example clauses are scoped prose. Bare terminal
    success only carries execution meaning under an execution contract.

    In a conversational turn (no tool was attempted and nothing obliged one)
    a passive or generic sentence describes the world, not this run: "The
    message was sent by Morse in 1844", "We added 2 and 3". Only a first-person
    or subjectless report ("I created the note", "Saved it."), or one naming a
    file path ("config.py was updated"), is still a claim.
    """
    if _BARE_SUCCESS.fullmatch(statement):
        return [('terminal', statement, original)] if execution_required else []
    actions = list(_EXECUTION_CLAIM.finditer(statement))
    leading = re.match(r'^\s*(?:successfully\s+)?(?:created|added|updated|edited|modified|wrote|saved|stored)\b', statement, re.I)
    if leading:
        actions.insert(0, leading)
    if conversational:
        actions = [match for match in actions if match is leading or _SELF_REPORT.match(match.group())
                   or _CLAIM_PATH.search(match.group())]
    candidates = [('action', match) for match in actions]
    for kind, pattern in [('metric', _UNATTESTED_TEST_METRIC), ('metric', _UNBOUNDED_SUCCESS),
                          ('test', _TEST_CLAIM), ('test', _TEST_STATUS_CLAIM)]:
        candidates.extend((kind, match) for match in pattern.finditer(statement))
    claims = []
    for kind, match in candidates:
        # Scope markers after an asserted action do not make that action
        # hypothetical ("I ran pytest to see if ..."). An immediate conditional
        # continuation does qualify a result ("Tests passed if ...").
        if _NON_REPORT_SCOPE.search(statement[:match.start()]) or re.match(
                r'\s+(?:if|when|whenever|unless|until)\b', statement[match.end():], re.I):
            continue
        end = next((action.start() for action in actions if action.start() > match.start()), len(statement))
        scope = statement[match.start():end]
        if kind == 'action':
            if _MUTATION_CLAIM.search(match.group()):
                kind = 'mutation'
            elif _TEST_SUBJECT.search(scope):
                kind = 'test'
            else:
                kind = 'execution'
        claims.append((kind, scope, original[match.start():end]))
    return claims


_EFFECTS_QUALIFIER = ("This is reported from the application's own receipt. It is separate from the omitted statement, "
                      "which could not be verified; the omission is not a report that this operation failed.")
_UNSETTLED_QUALIFIER = ('Other operations attempted in this turn were not all confirmed, '
                        'so this does not report the whole task as complete.')


def _verified_effects(ledger: EvidenceLedger, stated: set[str]) -> str:
    """Independently verified commits, reported apart from withheld model prose.

    Only confirmed owner, session and project scoped receipts appear. Their
    presence never supports the model's statement: it is described as unverified
    and an unsettled turn is not presented as complete. ``stated`` holds the
    records whose receipt the server itself already placed in the answer; model
    prose that merely repeats receipt wording never suppresses this report.
    """
    pending = [item for item in ledger.resource_commits if item.record_id not in stated]
    if not pending:
        return ''
    text = resource_confirmation(pending) + ' ' + _EFFECTS_QUALIFIER
    return text if ledger._acknowledgement_safe else text + ' ' + _UNSETTLED_QUALIFIER


def _execution_required(ledger: EvidenceLedger) -> bool:
    # A routing signal prevents an empty turn from claiming success. It does
    # not impose a new artifact/verifier contract on a settled tool response.
    return (_execution_obligation(ledger.requirements)
            or (ledger.requirements.action_requested and not ledger.completed_operations()
                and not ledger.mail.something_done))


def _supported_prose(text: str, ledger: EvidenceLedger,
                     decision: CompletionDecision) -> tuple[str, str, set[str]]:
    """Remove unsupported assertions at statement boundaries.

    A resource-mutation statement that cannot be tied to a named identity is
    an acknowledgement, not a confirmation. When the turn's confirmed commits
    can stand for it, the statement is replaced once by the server's receipt
    text for those commits instead of being reported as unsupported. The
    third result names the records stated that way. A statement about mail that
    the email server's results do not show is replaced by those results.
    """
    incomplete = decision.reason if not decision.can_complete and decision.status != CompletionStatus.AWAITING_USER else ''
    execution_required = _execution_required(ledger)
    # Bare "Done." cannot stand for an external effect nobody verified.
    terminal_claims = execution_required or ledger.uncertain_patch_effect or bool(ledger.unverified_external_effects())
    kept = []
    removed = ''
    replaced = False
    confirmed = {}
    conversational = not ledger.events and not terminal_claims
    mail = ledger.mail.for_claims(scoped for _, scoped in _unquoted_statements(text))
    mail_facts = mail.facts() if mail and ledger.only_mail_effects() else ''
    # A bare "Done." next to a correct report of the same change needs no second one.
    mail_stated = bool(mail_facts) and not mail.notices() and any(
        mail.verdict(scoped) for _, scoped in _unquoted_statements(text))
    for statement, scoped in _unquoted_statements(text):
        why = ''
        acknowledged = ()
        mail_wrong = bool(mail_facts) and mail.verdict(scoped) is False
        for claim, scope, original in _current_run_claims(scoped, statement, execution_required=terminal_claims,
                                                          conversational=conversational):
            paths = tuple(match.group().rstrip('.') for match in _CLAIM_PATH.finditer(scope))
            if mail_facts and claim == 'mutation' and mail.describes_received(scope):
                continue
            if mail_facts and not mail_wrong and claim in {'terminal', 'mutation', 'execution'}:
                shown = mail.verdict(scope)
                if shown:
                    continue
                if shown is False or claim == 'terminal':
                    mail_wrong = True
            if mail_wrong:
                break
            if claim == 'metric':
                why = 'test counts, coverage or exhaustive correctness were not established by execution evidence'
            elif claim == 'test':
                identities = tuple(match.group().lower() for match in _TEST_IDENTITY.finditer(scope))
                if (decision.status not in {CompletionStatus.VERIFIED, CompletionStatus.UNVERIFIED}
                        or not ledger._supports_verifier_claim(identities, paths)):
                    why = 'no current passing executable verification supports the claim'
            elif claim == 'mutation':
                resource = _CLAIM_RESOURCE.search(scope)
                name = resource.group().lower() if resource else None
                if name and ledger.supports_resource_claim(name, scope, original):
                    pass
                elif not name and ledger._supports_artifact_claim(EvidenceKind.ARTIFACT_MUTATION, paths):
                    pass
                elif commits := ledger.acknowledged_resource_commits(name, scope, original):
                    acknowledged += commits
                elif not paths and ledger.supports_application_claim(scope, original):
                    pass
                elif conversational and not paths and describes_the_reply(scope, statement, text):
                    pass
                elif name:
                    why = f'no matching committed {name} supports the execution claim'
                else:
                    why = 'no matching artifact mutation supports the execution claim'
            elif claim == 'execution':
                # A generic assertion cannot be tied confidently to a receipt;
                # one naming operations this turn completed can.
                # Models put the names in code spans (I ran `manage_notes`
                # with `action="list"`), which the scoped text blanks: read
                # the operation names from the statement as written.
                if not ledger._supports_operation_claim(original):
                    why = 'no matching operation supports the execution claim'
            elif claim == 'terminal' and (ledger.uncertain_patch_effect or decision.status not in {
                    CompletionStatus.SATISFIED, CompletionStatus.VERIFIED}):
                why = incomplete or 'no successful execution supports completion'
            if why:
                break
        if mail_wrong:
            replaced = True
            if not mail_stated:
                mail_stated = True
                kept.append(statement[:len(statement) - len(statement.lstrip())] + mail_facts)
        elif why:
            removed = removed or why
        elif acknowledged:
            replaced = True
            fresh = [item for item in acknowledged if item.record_id not in confirmed]
            if fresh:
                confirmed.update((item.record_id, item) for item in fresh)
                indent = statement[:len(statement) - len(statement.lstrip())]
                receipt = resource_confirmation(fresh)
                # Only a whole, compatible acknowledgement of one settled
                # commit can accompany the receipt. Never copy a free-form suffix.
                if (decision.can_complete and len(ledger.resource_commits) == 1
                        and _BARE_RESOURCE_ACK.fullmatch(text.strip())):
                    receipt = text.strip() + ' ' + receipt
                kept.append(indent + receipt)
        else:
            kept.append(statement)
    prose = ''.join(kept).strip() if removed or replaced else text
    if mail_stated and not removed and not mail.something_done:
        removed = mail_facts
    return prose, removed, set(confirmed)


def completion_answer(text: str, ledger: EvidenceLedger, decision: CompletionDecision) -> tuple[str, str]:
    """Keep explanatory prose; remove unsupported assertions and attach facts.

    Exit status proves neither test counts nor coverage. A bad assertion is
    removed at statement boundaries instead of erasing an entire explanation.
    The execution outcome remains separate from a discarded model assertion.
    Unverified external effects are always stated by the server, so no
    surviving prose can present a reported remote success as a verified one.
    """
    answer, reason = _completion_answer(text, ledger, decision)
    return _disclose(answer, ledger), reason


def claims_without_evidence(text: str, journal: ActionJournal) -> bool:
    """Whether the text reports work that this turn has no evidence for."""
    if journal.completion_requirements is None:
        return False
    ledger = _ledger(journal, journal.completion_requirements)
    return bool(_supported_prose(text, ledger, ledger.evaluate())[1])


def _disclose(answer: str, ledger: EvidenceLedger) -> str:
    """Append the server's facts for unverified external effects."""
    disclosure = _disclosure(answer, ledger)
    return answer.rstrip() + disclosure if disclosure else answer


def _disclosure(answer: str, ledger: EvidenceLedger) -> str:
    """Build the complete server-owned disclosure independently of prose length."""
    summary = ' '.join(fact for fact in ledger.effect_disclosures() if fact not in answer)
    if not summary:
        return ''
    return ('\n\n' + summary) if answer.strip() else summary


REQUEST_FAILED = 'Model request failed'


def with_failure_note(answer: str, message: str) -> str:
    """The saved text of a failed turn. The note has the status, so the plain notice goes."""
    note = f'[Agent stopped: {message}]'
    notice, _, rest = answer.strip().partition('\n\n')
    if notice == f'The task is incomplete: {REQUEST_FAILED}.':
        answer = rest
    return f'{answer.strip()}\n\n{note}' if answer.strip() else note


def _completion_answer(text: str, ledger: EvidenceLedger, decision: CompletionDecision) -> tuple[str, str]:
    incomplete = decision.reason if not decision.can_complete and decision.status != CompletionStatus.AWAITING_USER else ''
    execution_required = _execution_required(ledger)
    prose, removed, stated = _supported_prose(text, ledger, decision)
    mail = ledger.mail.for_claims(scoped for _, scoped in _unquoted_statements(text))
    if removed and not incomplete and mail and removed == mail.facts():
        # The mail results already stand where the unsupported statement was.
        return prose, removed
    effects = _verified_effects(ledger, stated) if removed else ''
    if incomplete or (removed and execution_required and decision.status in {CompletionStatus.UNVERIFIED, CompletionStatus.AWAITING_USER}):
        reason = incomplete or removed
        missing = (' Affected paths: ' + ', '.join(decision.missing_artifacts) + '.'
                   if decision.missing_artifacts else '')
        notice = 'The task is incomplete: ' + reason.rstrip('.') + '.' + missing
        recorded = [path for path in ledger.requirements.required_artifacts
                    if ledger._supports_artifact_claim(EvidenceKind.ARTIFACT_MUTATION, (path,))]
        if removed and recorded:
            notice += ' Recorded artifact mutation: ' + ', '.join(recorded) + '.'
        return notice + ('\n\n' + effects if effects else '') + ('\n\n' + prose if prose.strip() else ''), reason
    if removed and not execution_required and decision.status != CompletionStatus.VERIFIED:
        notice = 'Unsupported execution claims were omitted: ' + removed.rstrip('.') + '.'
        # The next turn reads this notice as its own words; say what did run
        # so it is not taken back as "nothing happened".
        completed = ledger.completed_operations()
        if completed:
            notice += ' Completed this turn: ' + ', '.join(completed) + '.'
        notice += '\n\n' + effects if effects else ''
        return (prose.rstrip() + '\n\n' + notice) if prose.strip() else notice, removed
    if decision.can_complete and (ledger.requirements.required_artifacts or ledger.requirements.verifier_required or removed):
        facts = []
        if ledger.requirements.required_artifacts:
            facts.append('Output available: ' + ', '.join(ledger.requirements.required_artifacts) + '.')
        if decision.status == CompletionStatus.VERIFIED or ledger._supports_verifier_claim():
            facts.append('The latest executable verification passed.')
        elif (ledger.requirements.required_artifacts
              and sum(e.kind == EvidenceKind.ARTIFACT_VALIDATION and e.tool == "read_file"
                      and e.authoritative and e.success and e.event_id in decision.evidence_ids
                      for e in ledger.events) == len(ledger.requirements.required_artifacts)):
            facts.append('Artifact readback verified. No passing executable test result was recorded.')
        else:
            facts.append('No passing executable test result was recorded.')
        summary = ' '.join(([effects] if effects else []) + facts)
        return (prose.rstrip() + '\n\n' + summary) if prose.strip() else summary, removed
    return prose, removed


NO_TOOL_USED = '*Ajax did not use a tool for this reply, so please check that it was really done.*'


def _ajax_answer(text: str, ledger: EvidenceLedger, claim: str) -> str:
    """Ajax's answer as Ajax wrote it. A line follows when no tool worked, or when the mail results say otherwise."""
    answer = re.split(r'</think>\s*', text, flags=re.I)[-1]
    mail = ledger.mail.for_claims(scoped for _, scoped in _unquoted_statements(answer))
    contradicted = bool(mail) and ledger.only_mail_effects() and any(
        mail.verdict(scoped) is False for _, scoped in _unquoted_statements(answer))
    results = mail.facts() if contradicted else ' '.join(mail.notices())
    if results:
        return answer.rstrip() + ('' if results in answer else '\n\n' + results)
    if claim and answer.strip() and not ledger.ran_a_tool():
        return answer.rstrip() + '\n\n' + NO_TOOL_USED
    return answer


_TAKEOVER_NOTE = '\n\n[teacher-takeover]'   # appended to the user's request by teacher_escalation


def _trusted_request_text(messages, *, nested: bool, takeover: bool) -> str:
    """The text a literal verification command may be read from.

    The last user-role message that is not marked untrusted (tool output and retrieved text are folded
    into the conversation as untrusted user-role entries), with list content joined from its text parts
    as the coordinator does. A nested run's task text is written by the parent model and names nothing;
    the one exception is a teacher takeover, whose message is the user's own request followed by a
    server-written note that is cut off.
    """
    if nested and not takeover:
        return ''
    for message in reversed(messages or []):
        if message.get('role') != 'user':
            continue
        metadata = message.get('metadata')
        if isinstance(metadata, dict) and metadata.get('trusted') is False:
            continue
        content = message.get('content', '')
        if isinstance(content, list):
            content = ' '.join(str(b.get('text', '')) for b in content if isinstance(b, dict))
        if not isinstance(content, str):
            return ''
        return content.split(_TAKEOVER_NOTE, 1)[0] if takeover else content
    return ''


def _event(data: dict) -> str:
    return 'data: ' + json.dumps(data) + '\n\n'


def with_completion_gate(func, *, holder: ExecutionInvocationHolder | None = None):
    """Reuse an explicitly prepared root for a dormant durable consumer."""
    call_signature = signature(func)

    @wraps(func)
    async def wrapped(*args, **kwargs):
        started = perf_counter()
        first_answer_at = None
        arguments = call_signature.bind(*args, **kwargs)
        arguments.apply_defaults()
        bound = arguments.arguments
        if holder is not None:
            if (current_journal() is not None or bound.get('_parent_run_id') or bound.get('_is_teacher_run')
                    or not holder.authority.bound_to(owner=bound.get('owner'), session_id=bound.get('session_id'),
                                                     workspace=bound.get('workspace'))):
                raise ValueError('Prepared completion requires the exact root request binding')
        messages = bound.get('messages') or []
        instruction = next((m.get('content', '') for m in reversed(messages)
                            if m.get('role') == 'user' and isinstance(m.get('content'), str)), '')
        context = bound.get('client_runtime_context') or {}
        # Literal verification commands are read only from the user's own, trusted, top-level message
        # (see ``_trusted_request_text``); nothing else can introduce one.
        trusted_instruction = _trusted_request_text(
            messages, nested=bool(bound.get('_parent_run_id') or current_journal() is not None),
            takeover=bool(bound.get('_is_teacher_run')))
        requirements = requirements_from_runtime_context(
            context, instruction=instruction, command_instruction=trusted_instruction)
        from src.tool_execution import vet_workspace
        # A completion declaration is not a filesystem permission. Only the
        # explicit, vetted runtime workspace may be read for artifact versions.
        trusted_workspace = vet_workspace(bound.get('workspace')) if bound.get('workspace') else ''
        from backend.agent.capabilities import explanatory_request, explicit_execution_request, explicit_manager_write
        from backend.agent.mail_outcomes import asks_for_mail_change
        from src.action_intents import classify_tool_intent

        contract = bound.get('turn_contract')
        action_requested = bool(getattr(contract, 'required', ()) or getattr(contract, 'unavailable', ())
                                or explicit_manager_write(trusted_instruction)
                                or explicit_execution_request(trusted_instruction)
                                or (not explanatory_request(trusted_instruction)
                                    and classify_tool_intent(trusted_instruction).needs_tools))
        mail_change = asks_for_mail_change(trusted_instruction)
        requirements = replace(requirements, workspace_root=trusted_workspace or '',
                               action_requested=action_requested, mail_change_requested=mail_change)
        # The user's literal commands are fixed by the instruction alone; nothing
        # the inner stream declares later can add or remove them.
        user_commands = (requirements.required_commands, requirements.unresolved_commands)
        from src.ajax_model import is_ajax_model
        ajax = is_ajax_model(bound.get('model'))
        parent = current_journal()
        parent_run_id = bound.get('_parent_run_id') or (parent.run_id if parent is not None else None)
        if holder is None:
            journal = ActionJournal(
                workspace=requirements.workspace_root, observed_artifacts=requirements.required_artifacts,
                parent_run_id=parent_run_id)
            # One log per run lineage gives child and parent effects a total order.
            if parent is not None and parent.effects is not None:
                journal.effects = parent.effects
            else:
                inherited = get_takeover_effects(parent_run_id)
                journal.effects = inherited if inherited is not None else EffectLog(journal.run_id)
        else:
            journal = holder.invocation.journal
        journal.completion_requirements = requirements
        # Answer text goes out at once, as a draft. The checks below run when
        # the turn ends and replace it if they find a claim without evidence.
        # A final response comes last, so it waits for them.
        draft = ''
        reasoning = ''
        final_event: dict | None = None
        metrics_events: list[dict] = []
        answer = ''
        done = False
        awaiting = False
        exhausted = False
        provider_error: str | None = None
        invocation = holder.invocation if holder is not None else ExecutionInvocation(
            journal=journal, authority=active_request_authority(),
            endpoint_url=bound.get('endpoint_url'), model=bound.get('model'),
            schema_profile=tool_schema_profile(bound.get('model')),
            selection_mode=getattr(bound.get('turn_contract'), 'selection_mode', None),
            budget=InvocationBudget(
                max_tokens=bound.get('max_tokens'), max_rounds=bound.get('max_rounds'),
                max_tool_calls=bound.get('max_tool_calls'), context_length=bound.get('context_length')),
            workload=bound.get('workload'), history_session=bound.get('history_session'))
        scope = holder.scoped_body() if holder is not None else nullcontext()
        with bind_invocation(invocation):
            async with scope, aclosing(
                holder.consume(func(*args, **kwargs)) if holder is not None else func(*args, **kwargs)
            ) as stream:
                async for chunk in stream:
                    if chunk.strip() == 'data: [DONE]':
                        done = True
                        continue
                    try:
                        data = json.loads(chunk[6:]) if chunk.startswith('data: ') else None
                    except (ValueError, TypeError):
                        data = None
                    if not isinstance(data, dict):
                        if chunk.startswith('event: error'):
                            # The inner stream may still emit failed-terminal
                            # diagnostics. Hold the original error until those
                            # and the checked answer have been released.
                            provider_error = provider_error or chunk
                            continue
                        yield chunk
                        continue
                    if journal.completion_requirements is not requirements:
                        requirements = journal.completion_requirements
                        user_commands = (requirements.required_commands, requirements.unresolved_commands)
                    kind = data.get('type')
                    if kind == 'completion_decision':
                        existing = data.get('data') or {}
                        awaiting |= existing.get('status') == 'awaiting_user'
                        exhausted |= existing.get('status') == 'exhausted'
                        continue
                    if kind in {'metrics', 'agent_terminal'}:
                        metrics_events.append(data)
                        declared = (data.get('data') or {}).get('completion_requirements')
                        awaiting |= bool((data.get('data') or {}).get('missing_workspace'))
                        if isinstance(declared, dict):
                            requirements = requirements_from_runtime_context({'completion_requirements': declared})
                            requirements = replace(
                                requirements, workspace_root=trusted_workspace or '',
                                action_requested=action_requested, mail_change_requested=mail_change,
                                required_commands=user_commands[0], unresolved_commands=user_commands[1],
                                verifier_required=requirements.verifier_required or bool(user_commands[0]))
                            journal.completion_requirements = requirements
                            # New obligations affect future receipts only. Never
                            # backfill historical versions with present bytes.
                            journal.observed_artifacts = tuple(dict.fromkeys(
                                (*journal.observed_artifacts, *requirements.required_artifacts)))
                        continue
                    if kind == 'ask_user':
                        awaiting = True
                        payload = data.get('data') or {}
                        if isinstance(payload.get('question'), str) and not ajax:
                            current = _ledger(journal, requirements)
                            question, why = completion_answer(payload['question'], current, current.evaluate(awaiting_user=True))
                            if why:
                                data = {**data, 'data': {**payload, 'question': question}}
                                chunk = _event(data)
                    if kind == 'final_response':
                        if first_answer_at is None:
                            first_answer_at = perf_counter()
                        answer = str(data.get('content') or '')
                        draft += answer
                        final_event = data
                        continue
                    if 'delta' in data or isinstance(data.get('thinking'), str):
                        if first_answer_at is None:
                            first_answer_at = perf_counter()
                        # Boolean thinking=True marks a reasoning-only delta;
                        # a textual thinking companion must not hide an answer
                        # delta.
                        if isinstance(data.get('thinking'), str):
                            reasoning += data['thinking']
                            yield _event({'delta': data['thinking'], 'thinking': True})
                            data = {key: value for key, value in data.items() if key != 'thinking'}
                            if 'delta' not in data:
                                continue
                        if data.get('thinking') is True:
                            reasoning += str(data.get('delta') or '')
                        else:
                            if final_event is not None:
                                yield _event(final_event)
                                final_event = None
                                answer = ''
                            answer += str(data.get('delta') or '')
                            draft += str(data.get('delta') or '')
                        yield _event(data)
                        continue
                    yield chunk
            if provider_error and not draft and not reasoning and not metrics_events:
                yield provider_error
                return
            presentation_replaced = False
            if not provider_error and final_event is None and requirements.required_artifacts:
                terminal_texts = next((event.get('data', {}).get('round_texts')
                                       for event in reversed(metrics_events)
                                       if isinstance(event.get('data', {}).get('round_texts'), list)
                                       and all(isinstance(text, str) for text in event['data']['round_texts'])), None)
                if terminal_texts is not None:
                    terminal_answer = '\n\n'.join(text for text in terminal_texts if text.strip())
                    if ''.join(terminal_answer.split()) != ''.join(answer.split()):
                        # The loop can retract a rejected round whose text was
                        # already shown. Terminal prose still passes this gate.
                        presentation_replaced = True
                        answer = terminal_answer
                        draft = ''
            ledger = _ledger(journal, requirements)
            decision = ledger.evaluate(exhausted=exhausted, awaiting_user=awaiting)
            if provider_error:
                reached_limit = parse_provider_failure(provider_error).output_limit
                decision = replace(decision, status=CompletionStatus.FAILED, can_complete=False,
                                   reason=OUTPUT_LIMIT_MESSAGE if reached_limit else REQUEST_FAILED)
            # Exhaustion limits execution; factual source synthesis can remain
            # useful and must not be replaced merely because the budget ended.
            synthesis = exhausted and not provider_error and not _BARE_RESOURCE_ACK.fullmatch(answer.strip())
            presentation_decision = ledger.evaluate(awaiting_user=awaiting) if synthesis else decision
            filtered_answer, reason = _completion_answer(answer, ledger, presentation_decision)
            safe_answer = _disclose(filtered_answer, ledger)
            # Evaluate each earlier draft as well as the final replacement, so
            # that no unsupported intermediate success claim stays.
            _, unsafe_draft = completion_answer(draft, ledger, presentation_decision)
            as_written = (ajax and bool(answer.strip()) and not provider_error
                          and not requirements.required_artifacts and not requirements.verifier_required)
            if as_written:
                safe_answer = filtered_answer = _ajax_answer(answer, ledger, reason)
                reason = unsafe_draft = ''
            if final_event is None and not answer.strip() and unsafe_draft:
                reason = reason or unsafe_draft
                safe_answer, _ = completion_answer(draft, ledger, presentation_decision)
            if not safe_answer.strip() and not awaiting and not provider_error:
                safe_answer = 'The model ended without a visible answer.'
                if ledger.mail:
                    safe_answer = ledger.mail.facts() + '\n\n' + safe_answer
                if ledger.resource_commits:
                    safe_answer = resource_confirmation(ledger.resource_commits) + '\n\n' + safe_answer
                if decision.can_complete:
                    decision = replace(decision, status=CompletionStatus.BLOCKED, can_complete=False,
                                       reason='The model ended without a visible answer')
            if reason and _execution_required(ledger) and decision.can_complete and decision.status == CompletionStatus.UNVERIFIED:
                decision = CompletionDecision(CompletionStatus.UNVERIFIED, False, reason,
                                              decision.evidence_ids, decision.missing_artifacts)
            if holder is not None:
                holder.record_completion_decision(decision)
            if not provider_error:
                yield _event({'type': 'completion_decision', 'data': decision.to_dict()})
            # When the only change is the server's effect disclosure, the
            # shown answer stays and the disclosure follows it, so no
            # earlier-round text is dropped.
            disclosure = '' if as_written else _disclosure(filtered_answer, ledger)
            disclosure_only = bool(disclosure) and not (presentation_replaced or reason or unsafe_draft
                                                        or filtered_answer != answer)
            replaced_answer = not disclosure_only and bool(
                presentation_replaced or reason or unsafe_draft or safe_answer != answer)
            if replaced_answer:
                _, unsafe_reasoning = completion_answer(
                    reasoning, ledger, replace(presentation_decision, can_complete=True))
                yield _event({'type': 'final_response', 'content': safe_answer,
                              **({'drop_reasoning': True} if unsafe_reasoning else {})})
            elif final_event is not None:
                yield _event({**final_event, 'content': safe_answer})
            elif disclosure_only:
                yield _event({'delta': disclosure})
            if provider_error:
                yield _event({'type': 'completion_decision', 'data': decision.to_dict()})
            for event in metrics_events:
                metadata = event.setdefault('data', {})
                metadata.update(completion_decision=decision.to_dict(), evidence_events=ledger.to_list(),
                                action_receipts=journal.to_list(), completion_requirements=requirements.to_dict(),
                                run_id=invocation.journal_invocation_id,
                                parent_run_id=invocation.parent_journal_invocation_id)
                if ledger.effects:
                    metadata['effect_assessments'] = [entry['assessment'].to_dict() for entry in ledger.effects]
                metadata['completion_gate'] = {
                    'first_visible_answer_seconds': (first_answer_at or perf_counter()) - started,
                    'additional_provider_calls': 0,
                    'answer_replaced': replaced_answer,
                }
                if replaced_answer:
                    if not provider_error:
                        metadata['round_texts'] = [safe_answer]
                    metadata['completion_gate_reason'] = reason or unsafe_draft or 'receipt_summary'
                elif disclosure_only and metadata.get('round_texts') and isinstance(metadata['round_texts'], list) \
                        and isinstance(metadata['round_texts'][-1], str):
                    # Reload renders round_texts: keep the disclosure with them.
                    metadata['round_texts'] = [*metadata['round_texts'][:-1], metadata['round_texts'][-1].rstrip() + disclosure]
                if provider_error and isinstance(metadata.get('round_texts'), list):
                    # Failed rounds stay as per-round diagnostics, but they are
                    # rendered again on reload. Apply the same statement filter
                    # as the live answer so a rejected claim cannot reappear.
                    metadata['round_texts'] = [
                        _supported_prose(text, ledger, presentation_decision)[0] if isinstance(text, str) else text
                        for text in metadata['round_texts']]
                if isinstance(metadata.get('thinking'), str) and not as_written:
                    _, unsafe_thinking = completion_answer(metadata['thinking'], ledger,
                        replace(presentation_decision, can_complete=True))
                    if unsafe_thinking:
                        metadata.pop('thinking')
                yield _event(event)
            if provider_error:
                yield provider_error
                return
            if done and holder is None:
                yield 'data: [DONE]\n\n'

    return wrapped
