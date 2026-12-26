"""One typed context resolution per compact chat turn, end to end.

These tests keep the conftest offline guard active on purpose: the real route,
agent loop and compact runtime run, only the resolver's HTTP/DNS edges are
offline, and ``context_probe_ledger`` records every metadata request.
"""
import pytest

import src.model_context as model_context
from src.agent_runtime import context_resolution as cr
from src.agent_runtime.context_resolution import (
    ContextEvidence,
    ContextObservation,
    combine_observations,
)
from tests.test_foreground_model_routing import _RouteRequest, _chat_stream_endpoint

COMPACT_MODEL = "odysseus-qwen3.5-tools-pre-heretic"


@pytest.mark.parametrize("compact", [True, False])
async def test_chat_route_reuses_prepared_context_resolution(monkeypatch, context_probe_ledger, compact):
    captured, seen = {}, []
    endpoint = _chat_stream_endpoint(monkeypatch, "agent", captured, capture_context=True,
                                     session_model=COMPACT_MODEL if compact else "selected-model")

    async def record(*args, **kwargs):
        seen.append(kwargs)
        yield "data: [DONE]\n\n"

    monkeypatch.setattr("src.agent_runtime.canonical_adapter.stream_application_turn", record)
    request = _RouteRequest("agent")
    request._form.update({"message": "hello", "compare_mode": "false"})
    response = await endpoint(request)
    async for _ in response.body_iterator:
        pass

    [application_options] = seen
    resolution = captured["build_context"]["context_resolution"]
    assert application_options.get("context_resolution") is resolution
    if compact:
        assert context_probe_ledger == [{
            "url": "https://selected.example/v1/models",
            "headers": {"Authorization": "Bearer selected"},
        }]
        assert resolution.applies_to("https://selected.example/v1", COMPACT_MODEL)
        assert resolution.evidence is ContextEvidence.KNOWN_TABLE
    else:
        assert resolution is None
        assert context_probe_ledger == []


def _context_harness(monkeypatch):
    from tests.test_kv_cache_invalidation_2927 import _build_context_harness, _install_chat_helpers_stubs

    chat_helpers = _install_chat_helpers_stubs(monkeypatch)
    sess, request, chat_handler, chat_processor = _build_context_harness(monkeypatch, chat_helpers, history=[])
    legacy = []
    monkeypatch.setattr(
        chat_helpers, "get_context_length",
        lambda *args: legacy.append(args) or 8192,
    )
    compactions = []

    async def recording_maybe_compact(sess, endpoint_url, model, messages, headers, owner=None, **kwargs):
        compactions.append(kwargs)
        return messages, kwargs.get("context_length", 8192), False

    monkeypatch.setattr(chat_helpers, "maybe_compact", recording_maybe_compact)
    return chat_helpers, (sess, request, chat_handler, chat_processor), legacy, compactions


@pytest.mark.asyncio
@pytest.mark.parametrize("defer", [False, True])
async def test_build_chat_context_shapes_with_the_prepared_resolution(monkeypatch, defer):
    chat_helpers, (sess, request, handler, processor), legacy, compactions = _context_harness(monkeypatch)
    prepared = combine_observations([
        ContextObservation(ContextEvidence.PROVIDER_ADVERTISED, 32768, "models_catalog"),
    ])
    ctx = await chat_helpers.build_chat_context(
        sess=sess, request=request, chat_handler=handler, chat_processor=processor,
        message="hello", session_id="s", defer_context_shaping=defer,
        context_resolution=prepared,
    )
    assert legacy == []
    assert ctx.context_length == 32768
    assert compactions == ([] if defer else [{"context_length": 32768}])


@pytest.mark.asyncio
async def test_build_chat_context_unknown_resolution_shapes_with_legacy_default(monkeypatch):
    chat_helpers, (sess, request, handler, processor), legacy, compactions = _context_harness(monkeypatch)
    ctx = await chat_helpers.build_chat_context(
        sess=sess, request=request, chat_handler=handler, chat_processor=processor,
        message="hello", session_id="s", context_resolution=combine_observations([]),
    )
    # Shaping still needs a number, but no probe and no provenance is created.
    assert legacy == []
    assert ctx.context_length == model_context.DEFAULT_CONTEXT
    assert compactions == [{"context_length": model_context.DEFAULT_CONTEXT}]


@pytest.mark.asyncio
async def test_build_chat_context_without_resolution_keeps_legacy_lookup(monkeypatch):
    chat_helpers, (sess, request, handler, processor), legacy, compactions = _context_harness(monkeypatch)
    await chat_helpers.build_chat_context(
        sess=sess, request=request, chat_handler=handler, chat_processor=processor,
        message="hello", session_id="s", defer_context_shaping=True,
    )
    assert len(legacy) == 1
    assert compactions == []


@pytest.mark.asyncio
async def test_offline_guard_replaces_only_io_edges(context_probe_ledger):
    """The conftest guard must not mask the resolver itself."""
    headers = {"Authorization": "Bearer selected", "Content-Type": "application/json"}
    first = await cr.resolve_effective_context("https://selected.example/v1", "gpt-4o", headers=headers)
    second = await cr.resolve_effective_context("https://selected.example/v1", "gpt-4o", headers=headers)
    # Real request construction and credential scoping ran...
    assert context_probe_ledger == [{
        "url": "https://selected.example/v1/models",
        "headers": {"Authorization": "Bearer selected"},
    }]
    # ...as did real error mapping, evidence selection and caching.
    assert first.probe_errors == ("models:transport_error",)
    assert (first.evidence, first.effective) == (ContextEvidence.KNOWN_TABLE, 128000)
    assert second.cached and not second.provider_io


# ---------------------------------------------------------------------------


def test_compact_selection_rule_and_contract_stamp():
    from src.agent_runtime.runtime_selection import (
        COMPACT_PREVIEW_MODE, is_compact_preview_contract, uses_compact_preview_runtime,
    )
    from routes.chat_routes import _turn_contract_enabled
    from types import SimpleNamespace

    facts = dict(
        clean_route_requested=True, turn_contract_enabled=True,
        agent_mode=True, agent_permitted=True, image_generation=False,
    )
    assert uses_compact_preview_runtime(**facts)
    for name, value in (
        ("clean_route_requested", False), ("turn_contract_enabled", False),
        ("agent_mode", False), ("agent_permitted", False), ("image_generation", True),
    ):
        assert not uses_compact_preview_runtime(**{**facts, name: value}), name
    # An exact tool approval opts the turn out through the contract policy.
    assert not uses_compact_preview_runtime(**{**facts, "turn_contract_enabled": _turn_contract_enabled(
        exact_tool_approval=object(), runtime_surface="", native_workspace_contract=False,
        clean_v3_route=True,
    )})
    # The route stamps contracts with the same constant the loop checks.
    assert is_compact_preview_contract(SimpleNamespace(selection_mode=COMPACT_PREVIEW_MODE))
    assert not is_compact_preview_contract(SimpleNamespace(selection_mode="routed"))
    assert not is_compact_preview_contract(None)


def test_synthetic_request_without_app_scope_does_not_gain_agent_privilege():
    """A synthetic Request without scope['app'] must not crash or gain privileges."""
    from starlette.requests import Request
    from routes.chat_routes import _request_privileges
    from src.agent_runtime.runtime_selection import uses_compact_preview_runtime

    req = Request({"type": "http", "method": "POST", "path": "/api/chat_stream", "headers": []})
    privs = _request_privileges(req, "alice")
    assert privs == {}
    assert privs.get("can_use_agent") is None

    # Plain chat without app/auth state must not qualify for compact agent preview
    selected = uses_compact_preview_runtime(
        clean_route_requested=True,
        turn_contract_enabled=True,
        agent_mode=False,
        agent_permitted=privs.get("can_use_agent", True),
        image_generation=False,
    )
    assert not selected
