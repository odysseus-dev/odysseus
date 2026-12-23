"""Decisions for a provider ``event: error`` inside one agent round.

``stream_agent_loop`` owns SSE emission, usage finalization and generator
control flow. This module owns only the choice of what to do, as immutable data
computed from facts the coordinator has already gathered, so every branch can be
tested without a generator.

There are exactly four outcomes. They are kept distinct because the coordinator
treats them differently:

``RETRY_AFTER_LOOP``
    Leave the provider stream loop without surfacing the error. The existing
    after-loop empty-response handling issues the next request, now with a
    bounded output budget. The error event is not forwarded.
``RECOVER_VERIFIED_ARTIFACT``
    The requested deliverable already exists and was inspected after its latest
    edit. Forward the error, then finish with a deterministic completion text.
``RECOVER_WEB_EVIDENCE``
    A completed web search supplies evidence. Forward the error, then finish
    with an answer built from that evidence.
``TERMINATE``
    Forward the error and end the turn as a failure. Whether terminal metadata
    and a user-facing failure text are also emitted is part of the decision.

Context-window overflow and token-budget recovery are not decided here. They
are retried inside ``llm_core.stream_llm_with_fallback`` before an error event
can reach the agent loop. Continuing the round after an error is not a
possibility the loop has ever offered, so it is deliberately not an action.

A provider error is never authority to run a tool. Nothing in this module
returns an action that would, and the coordinator has no branch that would.
"""
from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Optional

from src.llm_core import TRUNCATED_PROVIDER_ROUND, _normalize_http_status

# A read-before-edit round can consume most of a small local server's real
# window, so one retry gets a bounded coding budget. A compact route may start
# with a tiny answer cap that cannot hold a tool call after a file read.
WORKSPACE_READ_RETRY_MAX_TOKENS = 1024
WORKSPACE_READ_RETRY_LIMIT = 1

NO_OUTPUT_TEXT = "The model provider returned no usable output. No workspace change was made."
NO_OUTPUT_AFTER_WORKSPACE_READ_TEXT = (
    "The model provider returned no usable output after inspecting the workspace. "
    "No file was changed. Retry the request; the workspace bridge is still connected."
)


# Not a failed request: the model ran out of the room it was given to answer.
OUTPUT_LIMIT_MESSAGE = "The reply reached the output limit"


class ProviderErrorAction(Enum):
    RETRY_AFTER_LOOP = "retry_after_loop"
    RECOVER_VERIFIED_ARTIFACT = "recover_verified_artifact"
    RECOVER_WEB_EVIDENCE = "recover_web_evidence"
    TERMINATE = "terminate"


class FailureTextSource(Enum):
    """Where the user-facing failure text for a blank terminal response comes from.

    ``NONE`` means the turn already has a visible response and none is added.
    ``MUTATION_SUMMARY`` needs a helper that lives with the coordinator, so the
    decision names the source and the coordinator renders it. The two fixed
    texts are rendered by :func:`failure_text`.

    There is no web-evidence source: a completed web search recovers the turn
    before a failure text is ever chosen, so that branch cannot be reached.
    """

    NONE = "none"
    MUTATION_SUMMARY = "mutation_summary"
    NO_OUTPUT = "no_output"
    NO_OUTPUT_AFTER_WORKSPACE_READ = "no_output_after_workspace_read"


@dataclass(frozen=True)
class ProviderFailure:
    """The sanitized public shape of a provider failure.

    Only the normalized HTTP status survives, and whether the reply ran into its
    output limit. Provider detail text is forwarded verbatim by the coordinator
    as the already sanitized error event and is never copied into terminal
    metadata or failure text.
    """

    status: Optional[int]
    output_limit: bool = False

    @property
    def message(self) -> str:
        if self.output_limit:
            return OUTPUT_LIMIT_MESSAGE
        if self.status is not None:
            return f"Model request failed (HTTP {self.status})"
        return "Model request failed"

    def as_dict(self) -> dict:
        return {"message": self.message, "status": self.status}

    @classmethod
    def from_dict(cls, value) -> "ProviderFailure":
        """Rebuild a failure from metadata without trusting its message text."""
        value = value if isinstance(value, dict) else {}
        return cls(
            status=_normalize_http_status(value.get("status")),
            output_limit=value.get("message") == OUTPUT_LIMIT_MESSAGE,
        )


@dataclass(frozen=True)
class ProviderErrorFacts:
    """What the coordinator knows when the terminal decision is made."""

    verified_artifact_ready: bool
    web_evidence_available: bool
    has_partial_output: bool
    has_visible_response: bool
    has_successful_mutation: bool
    workspace_read_requires_mutation: bool


@dataclass(frozen=True)
class ProviderErrorDecision:
    action: ProviderErrorAction
    failure: Optional[ProviderFailure] = None
    retry_max_tokens: Optional[int] = None
    emit_terminal_metadata: bool = False
    failure_text_source: FailureTextSource = FailureTextSource.NONE


def parse_provider_failure(chunk: str) -> ProviderFailure:
    """Extract the public facts from an ``event: error`` SSE chunk.

    Any malformed payload yields a failure with no status; it never raises.
    """
    try:
        error_line = next(
            line[6:] for line in chunk.splitlines() if line.startswith("data: ")
        )
        payload = json.loads(error_line)
        return ProviderFailure(
            status=_normalize_http_status(payload.get("status")),
            output_limit=payload.get("error") == TRUNCATED_PROVIDER_ROUND,
        )
    except Exception:
        return ProviderFailure(status=None)


def decide_workspace_read_retry(
    *,
    read_requires_mutation: bool,
    retries_used: int,
) -> Optional[ProviderErrorDecision]:
    """Grant the single bounded retry after a read that must lead to a mutation.

    Returns ``None`` when no retry is available, which means the error is
    handled as a terminal or recoverable failure.
    """
    if not read_requires_mutation or retries_used >= WORKSPACE_READ_RETRY_LIMIT:
        return None
    return ProviderErrorDecision(
        action=ProviderErrorAction.RETRY_AFTER_LOOP,
        retry_max_tokens=WORKSPACE_READ_RETRY_MAX_TOKENS,
    )


def decide_terminal_provider_error(
    chunk: str,
    facts: ProviderErrorFacts,
) -> ProviderErrorDecision:
    """Choose how a non-retried provider error ends the turn.

    Precedence is fixed: verified artifact, then web evidence, then failure.
    """
    failure = parse_provider_failure(chunk)
    if facts.verified_artifact_ready:
        return ProviderErrorDecision(
            action=ProviderErrorAction.RECOVER_VERIFIED_ARTIFACT, failure=failure,
        )
    if facts.web_evidence_available:
        return ProviderErrorDecision(
            action=ProviderErrorAction.RECOVER_WEB_EVIDENCE, failure=failure,
        )
    if facts.has_visible_response:
        source = FailureTextSource.NONE
    elif facts.has_successful_mutation:
        source = FailureTextSource.MUTATION_SUMMARY
    elif facts.workspace_read_requires_mutation:
        source = FailureTextSource.NO_OUTPUT_AFTER_WORKSPACE_READ
    else:
        source = FailureTextSource.NO_OUTPUT
    return ProviderErrorDecision(
        action=ProviderErrorAction.TERMINATE,
        failure=failure,
        emit_terminal_metadata=facts.has_partial_output,
        failure_text_source=source,
    )


def failure_text(source: FailureTextSource) -> Optional[str]:
    """Fixed failure texts. Sources that need coordinator helpers return ``None``."""
    if source is FailureTextSource.NO_OUTPUT:
        return NO_OUTPUT_TEXT
    if source is FailureTextSource.NO_OUTPUT_AFTER_WORKSPACE_READ:
        return NO_OUTPUT_AFTER_WORKSPACE_READ_TEXT
    return None


def terminal_round_text(partial_round: str, failure: ProviderFailure) -> str:
    """The failed round as recorded in terminal ``round_texts``."""
    note = f"[Agent stopped: {failure.message}]"
    return f"{partial_round}\n\n{note}" if partial_round else note


def verified_artifact_labels(required_artifacts: Sequence[str]) -> str:
    """Backticked basenames of the required artifacts, comma separated."""
    return ", ".join(f"`{Path(path).name or path}`" for path in required_artifacts)


def verified_artifact_text(required_artifacts: Sequence[str]) -> str:
    """Completion text for an artifact that was created and inspected."""
    return f"Done. Created and verified {verified_artifact_labels(required_artifacts)}."
