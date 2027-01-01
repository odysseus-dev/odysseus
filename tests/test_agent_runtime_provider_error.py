"""Pure decision contract for provider-error recovery."""


import pytest

from src.agent_runtime import provider_error as pe
from src.agent_runtime.provider_error import (
    FailureTextSource,
)


def _chunk(payload: str) -> str:
    return f"event: error\ndata: {payload}\n\n"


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


# --- terminal decisions -----------------------------------------------------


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


# --- immutability -----------------------------------------------------------
