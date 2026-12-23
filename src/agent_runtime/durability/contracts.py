"""Versioned descriptions, never reconstructed execution authority."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re

CONTRACT_VERSION = "1.0"
HEX_ID = re.compile(r"[a-f0-9]{32}\Z")
SHA256 = re.compile(r"[a-f0-9]{64}\Z")


class DurabilityError(RuntimeError):
    """No further work may be inferred from a failed persistence barrier."""


class Disabled(DurabilityError):
    pass


class Conflict(DurabilityError):
    pass


class ToolAuthorizationRevokedError(Conflict):
    """Raised when tool execution is refused due to administrative policy revocation."""

    def __init__(
        self,
        tool_name: str,
        expected_epoch: int | None,
        current_epoch: int | None,
        reason: str = "administratively revoked",
    ) -> None:
        super().__init__(
            f"Execution of tool '{tool_name}' rejected: {reason}. "
            f"Expected epoch {expected_epoch}, current epoch {current_epoch}."
        )
        self.tool_name = tool_name
        self.expected_epoch = expected_epoch
        self.current_epoch = current_epoch
        self.reason = reason


class StaleAttempt(Conflict):
    pass


class SavedResultUnavailable(Conflict):
    """The execution is still controlled, but its exact saved result is unavailable."""


class OutcomeUnknown(DurabilityError):
    """Transaction outcome/acknowledgment unknown; inspect the original key."""


class EvidenceError(DurabilityError):
    pass


class InspectionUnavailable(DurabilityError):
    pass


def text(value: str, name: str, *, maximum: int = 512) -> str:
    if not isinstance(value, str) or not value or len(value) > maximum or "\x00" in value:
        raise ValueError(f"Invalid {name}")
    return value


def canonical_json(value) -> str:
    """Only JSON primitives. No coercion, arbitrary object serialization or NaN."""
    def check(item, depth=0):
        if depth > 20:
            raise ValueError("JSON nesting exceeds control payload limit")
        if item is None or type(item) in (bool, int, float, str):
            return
        if type(item) is list:
            for child in item:
                check(child, depth + 1)
        elif type(item) is dict and all(type(k) is str for k in item):
            for child in item.values():
                check(child, depth + 1)
        else:
            raise ValueError("Control payload requires strict JSON primitives")
    check(value)
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    if len(encoded.encode("utf-8")) > 65536:
        raise ValueError("Control payload exceeds 64 KiB")
    return encoded


def digest(value) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class PreparedRequestV1:
    """References prepared by ingress, excluding credentials and raw payloads.

    input_ref must identify immutable prepared input. Input availability and
    authentication remain the enrolling caller's responsibility.
    """
    input_ref: str
    input_digest: str
    profile: str
    model: str | None = None
    max_tokens: int | None = None
    max_rounds: int | None = None
    max_tool_calls: int | None = None
    context_length: int | None = None

    def envelope(self) -> dict:
        text(self.input_ref, "input reference")
        if not isinstance(self.input_digest, str) or not SHA256.fullmatch(self.input_digest):
            raise ValueError("Prepared input requires a SHA256 digest")
        text(self.profile, "profile")
        if self.model is not None:
            text(self.model, "model")
        for limit in (self.max_tokens, self.max_rounds, self.max_tool_calls, self.context_length):
            if limit is not None and type(limit) is not int:
                raise ValueError("Limits must preserve integer/None semantics")
        return {"version": 1, **self.__dict__}


@dataclass(frozen=True)
class ExecutionCursor:
    logical_execution_id: str
    attempt_id: str
    generation: int
    row_revision: int


@dataclass(frozen=True)
class AttemptAttachmentV1:
    logical_execution_id: str
    attempt_id: str
    generation: int
    journal_invocation_id: str
    parent_journal_invocation_id: str | None
    root_effect_log_id: str
    owner_proof_ref: str
    authority_ref: str
    contract_version: str = CONTRACT_VERSION


@dataclass(frozen=True)
class ResultSaveAcknowledgmentV1:
    """Commit acknowledgment from save_in_transaction, not a message ID hint."""
    logical_execution_id: str
    owner: str
    session_id: str
    result_key: str
    payload_digest: str
    committed_ref: str
    event_seq: int


@dataclass(frozen=True)
class Admission:
    cursor: ExecutionCursor
    created: bool
    # Private identity capability, intentionally absent for duplicate lookup.
    ticket: object | None = None


@dataclass(frozen=True)
class OperationReservation:
    journal_invocation_id: str
    action_id: str
    logical_step_ref: str
    operation_digest: str
    binding_digest: str
    evidence_disposition: str
    resource_keys: tuple[str, ...] | None = None
    conflict_keys: tuple[str, ...] | None = None


@dataclass(frozen=True)
class SettlementV1:
    journal: object
    action: object
    capture: object
    dispatch_id: str | None
    append_disposition: str
    result_ref: str | None = None
    failure_ref: str | None = None
    entry_disposition: str = "UNENTERED"
    outcome_sequence: int | None = None
