"""Pure decision contract for provider-error recovery."""

import dataclasses

import pytest

from src.agent_runtime import provider_error as pe
from src.agent_runtime.provider_error import (
    FailureTextSource,
    ProviderErrorAction,
    ProviderErrorDecision,
    ProviderErrorFacts,
    ProviderFailure,
)


def _chunk(payload: str) -> str:
    return f"event: error\ndata: {payload}\n\n"


def _facts(**overrides) -> ProviderErrorFacts:
    base = dict(
        verified_artifact_ready=False,
        web_evidence_available=False,
        has_partial_output=False,
        has_visible_response=False,
        has_successful_mutation=False,
        workspace_read_requires_mutation=False,
    )
    base.update(overrides)
    return ProviderErrorFacts(**base)


# --- failure parsing --------------------------------------------------------

@pytest.mark.parametrize(
    "chunk, status, message",
    [
        (_chunk('{"status": 503}'), 503, "Model request failed (HTTP 503)"),
        (_chunk('{"status": "429"}'), 429, "Model request failed (HTTP 429)"),
        (_chunk('{"status": 429.0}'), 429, "Model request failed (HTTP 429)"),
        (_chunk('{"status": 99}'), None, "Model request failed"),
        (_chunk('{"status": 600}'), None, "Model request failed"),
        (_chunk('{"status": true}'), None, "Model request failed"),
        (_chunk('{"status": null}'), None, "Model request failed"),
        (_chunk('{"error": "x"}'), None, "Model request failed"),
        (_chunk("not-json"), None, "Model request failed"),
        (_chunk("[1, 2]"), None, "Model request failed"),
        (_chunk("null"), None, "Model request failed"),
        ("event: error\n\n", None, "Model request failed"),
        ("", None, "Model request failed"),
    ],
)
def test_parse_provider_failure_normalizes_status_and_never_raises(chunk, status, message):
    failure = pe.parse_provider_failure(chunk)

    assert failure.status == status
    assert failure.message == message
    assert failure.as_dict() == {"message": message, "status": status}


def test_failure_never_carries_provider_detail():
    failure = pe.parse_provider_failure(
        _chunk('{"status": 502, "error": "TAKEOVER_SECRET /srv/private"}')
    )

    assert "TAKEOVER_SECRET" not in repr(failure)
    assert "TAKEOVER_SECRET" not in str(failure.as_dict())


def test_parser_uses_first_data_line():
    chunk = 'event: error\ndata: {"status": 500}\ndata: {"status": 404}\n\n'

    assert pe.parse_provider_failure(chunk).status == 500


# --- bounded workspace retry -----------------------------------------------

def test_workspace_retry_is_granted_once_with_the_bounded_budget():
    decision = pe.decide_workspace_read_retry(
        read_requires_mutation=True, retries_used=0,
    )

    assert decision == ProviderErrorDecision(
        action=ProviderErrorAction.RETRY_AFTER_LOOP, retry_max_tokens=1024,
    )
    assert decision.failure is None
    assert decision.emit_terminal_metadata is False


@pytest.mark.parametrize(
    "requires, used",
    [(False, 0), (False, 1), (True, 1), (True, 2)],
)
def test_workspace_retry_is_withheld_without_a_pending_read_or_when_spent(requires, used):
    assert pe.decide_workspace_read_retry(
        read_requires_mutation=requires, retries_used=used,
    ) is None


# --- terminal decisions -----------------------------------------------------

def test_verified_artifact_takes_precedence_over_everything():
    decision = pe.decide_terminal_provider_error(
        _chunk('{"status": 504}'),
        _facts(
            verified_artifact_ready=True,
            web_evidence_available=True,
            has_partial_output=True,
            has_successful_mutation=True,
        ),
    )

    assert decision.action is ProviderErrorAction.RECOVER_VERIFIED_ARTIFACT
    assert decision.failure == ProviderFailure(status=504)
    assert decision.emit_terminal_metadata is False
    assert decision.failure_text_source is FailureTextSource.NONE


def test_web_evidence_recovers_when_no_artifact_is_verified():
    decision = pe.decide_terminal_provider_error(
        _chunk('{"status": 503}'),
        _facts(web_evidence_available=True, has_partial_output=True),
    )

    assert decision.action is ProviderErrorAction.RECOVER_WEB_EVIDENCE
    assert decision.emit_terminal_metadata is False


@pytest.mark.parametrize(
    "overrides, metadata, source",
    [
        ({}, False, FailureTextSource.NO_OUTPUT),
        (
            {"workspace_read_requires_mutation": True},
            False,
            FailureTextSource.NO_OUTPUT_AFTER_WORKSPACE_READ,
        ),
        (
            {"has_partial_output": True, "has_visible_response": True},
            True,
            FailureTextSource.NONE,
        ),
        (
            {"has_partial_output": True},
            True,
            FailureTextSource.NO_OUTPUT,
        ),
        (
            {"has_partial_output": True, "has_successful_mutation": True},
            True,
            FailureTextSource.MUTATION_SUMMARY,
        ),
        (
            {
                "has_partial_output": True,
                "has_successful_mutation": True,
                "workspace_read_requires_mutation": True,
            },
            True,
            FailureTextSource.MUTATION_SUMMARY,
        ),
        (
            {
                "has_partial_output": True,
                "has_visible_response": True,
                "has_successful_mutation": True,
            },
            True,
            FailureTextSource.NONE,
        ),
    ],
)
def test_terminal_failure_metadata_and_text_source(overrides, metadata, source):
    decision = pe.decide_terminal_provider_error(
        _chunk('{"status": 503}'), _facts(**overrides),
    )

    assert decision.action is ProviderErrorAction.TERMINATE
    assert decision.failure.status == 503
    assert decision.emit_terminal_metadata is metadata
    assert decision.failure_text_source is source
    assert decision.retry_max_tokens is None


def test_unparseable_error_still_terminates_with_a_status_free_failure():
    decision = pe.decide_terminal_provider_error("event: error\n\n", _facts())

    assert decision.action is ProviderErrorAction.TERMINATE
    assert decision.failure.as_dict() == {"message": "Model request failed", "status": None}


def test_no_decision_ever_continues_the_round():
    """Every action either leaves the loop or hands off to after-loop handling."""
    assert {action.value for action in ProviderErrorAction} == {
        "retry_after_loop",
        "recover_verified_artifact",
        "recover_web_evidence",
        "terminate",
    }


# --- text helpers -----------------------------------------------------------

def test_fixed_failure_texts_and_helper_owned_sources():
    assert pe.failure_text(FailureTextSource.NO_OUTPUT) == (
        "The model provider returned no usable output. No workspace change was made."
    )
    assert pe.failure_text(FailureTextSource.NO_OUTPUT_AFTER_WORKSPACE_READ) == (
        "The model provider returned no usable output after inspecting the workspace. "
        "No file was changed. Retry the request; the workspace bridge is still connected."
    )
    assert pe.failure_text(FailureTextSource.NONE) is None
    assert pe.failure_text(FailureTextSource.MUTATION_SUMMARY) is None


def test_terminal_round_text_appends_a_failure_note():
    failure = ProviderFailure(status=503)

    assert pe.terminal_round_text("partial", failure) == (
        "partial\n\n[Agent stopped: Model request failed (HTTP 503)]"
    )
    assert pe.terminal_round_text("", failure) == (
        "[Agent stopped: Model request failed (HTTP 503)]"
    )
    assert pe.terminal_round_text("", ProviderFailure(status=None)) == (
        "[Agent stopped: Model request failed]"
    )


def test_verified_artifact_text_names_each_artifact_by_basename():
    assert pe.verified_artifact_text(["/workspace/output.html"]) == (
        "Done. Created and verified `output.html`."
    )
    assert pe.verified_artifact_text(["/w/a.json", "b.txt"]) == (
        "Done. Created and verified `a.json`, `b.txt`."
    )
    assert pe.verified_artifact_text(["/"]) == "Done. Created and verified `/`."
    assert pe.verified_artifact_labels(["/w/a.json", "b.txt"]) == "`a.json`, `b.txt`"


# --- immutability -----------------------------------------------------------

@pytest.mark.parametrize(
    "value",
    [
        ProviderFailure(status=500),
        _facts(),
        ProviderErrorDecision(action=ProviderErrorAction.TERMINATE),
    ],
)
def test_contract_objects_are_immutable(value):
    field = dataclasses.fields(value)[0].name
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(value, field, None)
