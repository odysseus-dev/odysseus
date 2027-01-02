"""Pure consumer projection of the existing runtime SSE contract.

This reader owns no execution lifecycle. Text and tool output are presentation;
only server control events determine terminal truth. Never feed model text here.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Iterable

from core.note_agent_scope import SHARED_NOTE_RESULT_KEY
from src.agent_evidence import CompletionStatus


_RESOLVING_VERDICTS = frozenset({'state_observed', 'contradicted'})


def effect_is_unresolved(assessment: dict) -> bool:
    """Serialized form of ``EffectAssessment.unresolved_impact``.

    The operation may have changed state in a way no fresh evidence has
    settled: its executor did not report success, it was not a known no-op,
    and no later observation settled it. The completion gate may still let such
    a run end as unverified, which is not success for an unattended caller.
    """
    return (assessment.get('execution') not in {'reported_success', 'not_executed'}
            and assessment.get('impact') != 'none'
            and assessment.get('verdict') not in _RESOLVING_VERDICTS)


def _authorization_denied(receipt) -> bool:
    """Whether the server-authored action receipt records an authorization denial."""
    transitions = receipt.get('transitions') if isinstance(receipt, dict) else None
    return isinstance(transitions, list) and any(
        isinstance(item, dict) and item.get('stage') == 'authorization_denied' for item in transitions)


@dataclass
class RunOutcome:
    status: str = 'interrupted'
    run_id: str | None = None
    completion: dict | None = None
    answer: str = ''
    tool_events: list[dict] = field(default_factory=list)
    receipts: list[dict] = field(default_factory=list)
    effect_assessments: list[dict] = field(default_factory=list)
    error: str | None = None
    retry_safe: bool = False
    parent_run_id: str | None = None
    actual_model: str | None = None
    images_as_links: bool = False  # see ToolRunSecurityContext.images_as_links
    context_sources: list[str] = field(default_factory=list)  # untrusted text that was added to the request
    # Operations the server refused (authorization denied). Read from the
    # server-authored action receipt, never from model text.
    refusals: list[dict] = field(default_factory=list)

    @property
    def sources(self) -> list[str]:
        """What the run had read, by name, for a chat that stores only its answer."""
        from src.tool_history import CONTEXT_SOURCES_KEY, replayed_gate_sources
        return replayed_gate_sources({'role': 'assistant', 'content': self.answer, 'metadata': {
            CONTEXT_SOURCES_KEY: self.context_sources, 'tool_events': self.tool_events}})

    @property
    def successful(self) -> bool:
        return self.status in {'completed', 'completed_unverified'}

    @property
    def unresolved_effects(self) -> bool:
        """Whether any recorded operation may have changed state unsettled."""
        return any(effect_is_unresolved(item) for item in self.effect_assessments)

    @property
    def safe_to_complete(self) -> bool:
        """Shared boundary for delivery, chaining, grading and certification.

        A terminal gate decision does not settle effects. A later successful
        operation or model claim cannot clear an earlier assessment. Only the
        effect journal's observations can establish the required post-state.
        Known contradictory post-state is also insufficient for completion.
        """
        return self.successful and not self.effects_block_completion

    @property
    def effects_block_completion(self) -> bool:
        return (self.unresolved_effects
                or any(item.get('verdict') == 'contradicted' for item in self.effect_assessments))

    @property
    def completion_error(self) -> str | None:
        """Sanitized consumer failure, preserving the run's canonical status."""
        if not self.successful:
            return self.error
        if self.unresolved_effects:
            reason = 'an operation has an unresolved effect; manual review required'
        elif any(item.get('verdict') == 'contradicted' for item in self.effect_assessments):
            reason = 'an effect postcondition was contradicted; manual review required'
        else:
            return None
        return f'Execution outcome: {self.status} ({reason})'

    @property
    def scheduler_status(self) -> str:
        """Unattended runs never record success while an effect is unresolved.

        The run itself ended and keeps its own status, but delivery and task
        chaining follow ``success``, so an uncertain effect needs a person. A
        refused operation was not performed: the reply goes out and names it.
        """
        if self.safe_to_complete and (not self.refusals or self.answer.strip()):
            return 'success'
        return 'aborted' if self.status == 'cancelled' else 'error'

    @property
    def scheduler_error(self) -> str | None:
        """Sanitized reason for a scheduler status other than success."""
        if self.completion_error is None and self.refusals and not self.answer.strip():
            # A refused operation was not performed, and no reply can say so.
            return (f'Execution outcome: {self.status} (an operation was refused by server '
                    'authority and was not performed; manual review required)')
        return self.completion_error

    @property
    def skipped_steps(self) -> str:
        """The line that tells the reader of a task's reply what was not done."""
        if self.scheduler_status != 'success' or not self.refusals:
            return ''
        names = list(dict.fromkeys(str(item.get('tool') or 'tool').replace('_', ' ') for item in self.refusals))
        what, it = ('One step was', 'it') if len(self.refusals) == 1 else (f'{len(self.refusals)} steps were', 'them')
        return f"{what} skipped because this task is not allowed to do {it}: {', '.join(names)}."

    def __iter__(self):
        # Preserve the background drain's existing presentation interface.
        yield self.answer
        yield self.tool_events


class RunText(str):
    """Scheduler presentation with its execution outcome attached."""
    def __new__(cls, text: str, outcome: RunOutcome):
        result = super().__new__(cls, text)
        result.outcome = outcome
        return result


class OutcomeReader:
    """Incremental SSE reader; stores projections, never the stream itself."""
    def __init__(self):
        self.outcome = RunOutcome()
        self._buffer = ''
        self._failed = self._cancelled = self._malformed = False
        self._provider_error = False
        self._approval = self._dispatched = self._replaced = False
        self._round = 1
        self._status = None
        self._interrupted = False
        self._done = False
        self._takeover = False
        self._student_run_id: str | None = None
        self._segment = 0
        self._refusal_ids: set[str] = set()

    @property
    def segment(self) -> int:
        return self._segment

    @property
    def is_teacher_segment(self) -> bool:
        return self._takeover

    def _record_refusal(self, receipt, *, tool=None, round_number=None) -> None:
        if not _authorization_denied(receipt):
            return
        action_id = receipt.get('action_id')
        if isinstance(action_id, str) and action_id:
            if action_id in self._refusal_ids:
                return
            self._refusal_ids.add(action_id)
        self.outcome.refusals.append({
            'tool': tool or receipt.get('tool'),
            'round': round_number,
        })

    def feed(self, chunk: str) -> list[dict]:
        if not isinstance(chunk, str):
            self._malformed = True
            return []
        # Some in-process consumers historically pass one complete data frame
        # without the SSE separator. Keep accepting that producer shape.
        if not self._buffer and chunk.startswith('data: ') and '\n' not in chunk:
            body = chunk[6:]
            try:
                complete = body == '[DONE]' or isinstance(json.loads(body), dict)
            except ValueError:
                complete = False
            if complete:
                return self._frame(chunk)
        self._buffer += chunk
        self._buffer = self._buffer.replace('\r\n', '\n')
        events = []
        while '\n\n' in self._buffer:
            frame, self._buffer = self._buffer.split('\n\n', 1)
            events.extend(self._frame(frame))
        return events

    def _frame(self, frame: str) -> list[dict]:
        event = ''
        data = []
        for line in frame.splitlines():
            if line.startswith(':') or not line:
                continue
            key, _, value = line.partition(':')
            if key == 'event':
                event = value.lstrip(' ')
            elif key == 'data':
                data.append(value[1:] if value.startswith(' ') else value)
        if event == 'error':
            self._failed = self._provider_error = True
        body = '\n'.join(data)
        if body == '[DONE]' or not body:
            if body == '[DONE]':
                self._done = True
            return []
        try:
            payload = json.loads(body)
        except (ValueError, TypeError):
            self._malformed = True
            return []
        if not isinstance(payload, dict):
            self._malformed = True
            return []
        self._observe(payload)
        return [payload]

    def _observe(self, data: dict) -> None:
        out = self.outcome
        kind = data.get('type')
        if kind is not None and not isinstance(kind, str):
            self._malformed = True
            return
        if kind == 'error':
            self._failed = self._provider_error = True
        if kind == 'escalation_failed':
            self._failed = True

        if kind == 'teacher_takeover':
            # Strict validation: takeover must not be duplicate, cannot occur after
            # terminal completion or stream DONE, and cannot forge success.
            if self._takeover or self._done or self._status in {'verified', 'satisfied'} or self._cancelled:
                self._malformed = True
                return
            model = data.get('teacher_model')
            if model is not None and not isinstance(model, str):
                self._malformed = True
                return
            failure = data.get('student_failure')
            if failure is not None and not isinstance(failure, str):
                self._malformed = True
                return
            if 'data' in data and not isinstance(data.get('data'), dict):
                self._malformed = True
                return
            if 'run_id' in data and not isinstance(data.get('run_id'), str):
                self._malformed = True
                return
            if 'parent_run_id' in data and not isinstance(data.get('parent_run_id'), str):
                self._malformed = True
                return
            if 'teacher' in data and not isinstance(data.get('teacher'), bool):
                self._malformed = True
                return

            self._takeover = True
            self._segment = 1
            # Segment transition: superseded student draft answer is cleared.
            out.answer = ''
            out.actual_model = None
            self._replaced = False
            self._round = 1

            # Active segment status is reset; student gate rejection is cleared for teacher,
            # but provider errors remain fatal.
            self._student_run_id = out.run_id
            self._status = None
            out.completion = None
            if self._failed and not self._provider_error:
                self._failed = False

            meta = data.get('data') if isinstance(data.get('data'), dict) else data
            if isinstance(meta.get('run_id'), str):
                out.run_id = meta['run_id']
            if isinstance(meta.get('parent_run_id'), str):
                out.parent_run_id = meta['parent_run_id']
            elif self._student_run_id and out.run_id != self._student_run_id:
                out.parent_run_id = self._student_run_id
            return

        if kind == 'completion_decision':
            if self._done:
                self._malformed = True
                return
            completion = data.get('data')
            if not isinstance(completion, dict):
                self._malformed = True
            else:
                status = completion.get('status')
                if not isinstance(status, str) or status not in {
                        'verified', 'satisfied', 'unverified', 'failed', 'blocked', 'exhausted', 'awaiting_user'}:
                    self._malformed = True
                    return
                if status == 'failed':
                    self._failed = True
                if self._status is not None and self._status != status:
                    self._malformed = True
                self._status = status
                out.completion = completion.copy()

        if kind in {'metrics', 'agent_terminal'}:
            meta = data.get('data')
            if not isinstance(meta, dict):
                self._malformed = True
                return
            if isinstance(meta.get('model'), str) and meta['model'].strip():
                out.actual_model = meta['model']
            if isinstance(meta.get('run_id'), str):
                out.run_id = meta['run_id']
            if isinstance(meta.get('parent_run_id'), str):
                out.parent_run_id = meta['parent_run_id']
            elif self._takeover and self._student_run_id and out.run_id != self._student_run_id:
                out.parent_run_id = self._student_run_id
            for key, attribute in [('action_receipts', 'receipts'), ('effect_assessments', 'effect_assessments')]:
                if key in meta:
                    entries = meta[key]
                    if isinstance(entries, list) and all(isinstance(item, dict) for item in entries):
                        # Preserve earlier evidence even if later diagnostics omit it.
                        getattr(out, attribute).extend(item for item in entries if item not in getattr(out, attribute))
                        if attribute == 'receipts':
                            for item in entries:
                                self._record_refusal(item)
                    else:
                        self._malformed = True
            if isinstance(meta.get('status'), str) and meta['status'] in {'cancelled', 'stopped'}:
                self._cancelled = True

        if kind in {'cancelled', 'stopped'}:
            self._cancelled = True
        if kind == 'agent_step':
            out.images_as_links |= data.get('images_as_links') is True
            out.context_sources.extend(data.get('_turn_sources') or ())
            self._round = data.get('round', self._round)
        if kind in {'tool_start', 'tool_progress', 'tool_output'}:
            self._dispatched = True
        if kind == 'tool_output':
            card = {key: data.get(key) for key in ('tool', 'command', 'output', 'exit_code')}
            card['round'] = self._round
            if data.get(SHARED_NOTE_RESULT_KEY) is True:
                card[SHARED_NOTE_RESULT_KEY] = True
            self._record_refusal(
                data.get('action_receipt'), tool=data.get('tool'), round_number=self._round,
            )
            approval = data.get('ask_user')
            if isinstance(approval, dict):
                card['ask_user'] = approval.copy()
                self._approval |= approval.get('kind') == 'tool_approval'
            out.tool_events.append(card)
        if kind == 'ask_user':
            self._approval = True
        if kind == 'final_response':
            out.answer = str(data.get('content') or '')
            self._replaced = True
        elif isinstance(data.get('delta'), str) and data.get('thinking') is not True:
            if self._replaced:
                out.answer = ''
                self._replaced = False
            out.answer += data['delta']

    def finish(self, *, cancelled: bool = False, interrupted: bool = False) -> RunOutcome:
        self._cancelled |= cancelled
        self._interrupted |= interrupted
        if self._buffer.strip():
            # An unterminated frame may have lost terminal data in transit.
            if any(line.strip() == 'event: error' for line in self._buffer.splitlines()):
                self._failed = True
            self._malformed = True
            self._buffer = ''
        mapping = {'verified': 'completed', 'satisfied': 'completed',
                   'unverified': 'completed_unverified', 'blocked': 'blocked',
                   'exhausted': 'exhausted', 'awaiting_user': 'awaiting_user',
                   'failed': 'failed'}
        out = self.outcome
        if self._failed:
            out.status = 'failed'
        elif self._cancelled:
            out.status = 'cancelled'
        elif self._malformed or self._interrupted:
            out.status = 'interrupted'
        elif self._approval:
            out.status = 'awaiting_user'
        else:
            out.status = mapping.get(self._status, 'interrupted')
        # Do not persist upstream error text or model-written diagnostic reasons.
        reasons = {
            'failed': 'provider error' if self._provider_error else 'completion gate rejected execution',
            'cancelled': 'execution was stopped',
            'blocked': 'execution requirements were blocked',
            'exhausted': 'model-round budget exhausted',
            'awaiting_user': 'manual action required',
            'interrupted': ('malformed or incomplete SSE' if self._malformed else
                            'stream interrupted' if self._interrupted else
                            'stream ended without a trusted terminal outcome'),
        }
        out.error = None if out.successful else f'Execution outcome: {out.status} ({reasons[out.status]})'
        out.retry_safe = (out.status == 'failed' and self._provider_error and not self._interrupted and not self._malformed
                          and not self._dispatched and not out.receipts and not out.effect_assessments)
        return out


def read_outcome(chunks: Iterable[str], *, cancelled: bool = False) -> RunOutcome:
    reader = OutcomeReader()
    for chunk in chunks:
        reader.feed(chunk)
    return reader.finish(cancelled=cancelled)
