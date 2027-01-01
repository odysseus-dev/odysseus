"""Deterministic control-event reduction, never an effect/completion reducer."""
from dataclasses import dataclass

from .contracts import Conflict


@dataclass(frozen=True)
class ControlProjection:
    state: str
    event_seq: int
    row_revision: int
    cancel_requested: bool
    milestones: frozenset[str]
    attempt_id: str
    generation: int

    def matches(self, row) -> bool:
        return (self.state, self.event_seq, self.row_revision, self.cancel_requested,
                self.attempt_id, self.generation) == (
            row['state'], row['event_seq'], row['row_revision'], bool(row['cancel_requested']),
            row['current_attempt_id'], row['generation'])


def reduce_control_events(events) -> ControlProjection:
    """Reduce decoded (sequence,kind,payload_version,payload) control facts.

    This projection has no replay cursor, executable authority or success bit.
    It is useful to detect disagreement with the SQLite materialized fields.
    """
    state, cancelled, sequence = None, False, 0
    attempt_id, generation = None, 1
    body_start_granted = False
    milestones = set()
    fenced_grants = {}
    for seq, kind, version, payload in events:
        if seq != sequence + 1 or type(version) is not int or version != 1 or not isinstance(payload, dict):
            raise Conflict("Unsupported or inconsistent control event stream")
        if kind == "execution_admitted" and state is None:
            state = "admitted"
        elif kind == "attempt_allocated" and state == "admitted" and "attempt_allocated" not in milestones:
            attempt_id = payload.get("attempt_id")
            milestones.add(kind)
        elif (kind == "attempt_resumed" and state == "interrupted" and not cancelled
              and attempt_id is not None and not body_start_granted
              and type(payload.get("generation")) is int and payload["generation"] == generation + 1
              and payload.get("attempt_id") != attempt_id):
            attempt_id = payload.get("attempt_id")
            generation += 1
            state = "admitted"
        elif kind == "invocation_attached" and state == "admitted":
            state = "attached"
        elif kind == "invocation_start_granted" and state == "attached" and not cancelled:
            body_start_granted = True
            state = "active"
        elif kind in {"operation_prepared", "dispatch_granted"} and state == "active" and not cancelled:
            if kind == "dispatch_granted" and "fence" in payload:
                action_id = payload.get("action_id")
                if not isinstance(action_id, str) or not action_id or action_id in fenced_grants:
                    raise Conflict("Invalid fenced dispatch grant")
                fenced_grants[action_id] = seq
        elif kind == "dispatch_entered" and state == "active" and not cancelled:
            action_id, grant_seq = payload.get("action_id"), payload.get("grant_seq")
            if (not isinstance(action_id, str) or type(grant_seq) is not int
                    or fenced_grants.get(action_id) != grant_seq):
                raise Conflict("Dispatch entry has no matching unconsumed durable grant")
            fenced_grants[action_id] = None
        elif kind == "dispatch_abandoned" and state in {"active", "finalizing"}:
            pass
        elif kind == "evidence_linked" and state in {"active", "finalizing"}:
            pass
        elif kind == "execution_blocked" and state in {"active", "finalizing"}:
            state = "blocked"
        elif kind in {"interruption_recorded", "interruption_acknowledged"} and state in {"admitted", "attached", "active", "finalizing", "blocked", "interrupted"}:
            state = "interrupted"
        elif kind == "cancel_requested" and state in {"admitted", "attached", "active", "finalizing"} and not cancelled:
            cancelled = True
        elif kind in {"producer_finished", "stream_drained", "cleanup_settled", "result_saved"} and state in {"active", "finalizing"} and kind not in milestones:
            milestones.add(kind)
            state = "finalizing"
        elif (kind == "durable_finalized" and state == "finalizing"
              and {"producer_finished", "stream_drained", "cleanup_settled", "result_saved"} <= milestones):
            state = "closed"
        else:
            raise Conflict("Control event contradicts supported lifecycle")
        sequence = seq
    if state is None or not isinstance(attempt_id, str) or not attempt_id:
        raise Conflict("Missing execution admission event")
    return ControlProjection(state, sequence, sequence, cancelled, frozenset(milestones), attempt_id, generation)
