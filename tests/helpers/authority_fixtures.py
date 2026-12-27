"""Explicit authority fixtures for loop-level tests.

The chat route builds an execution-enabled authority only after it has validated
agent mode, plan mode and an administrator or single-user owner. Tests that
drive ``stream_agent_loop`` directly model that validated ingress by passing the
same server-sealed object. Execution permission is an explicit input here; it is
never derived from an owner name or from a tool schema.
"""
from src.agent_runtime.authority import create_request_authority


def trusted_execution_authority(text, *, owner="admin", session_id="", workspace=None, policy=None, **kwargs):
    return create_request_authority(
        text, owner=owner, session_id=session_id, workspace=workspace,
        policy=policy, execution_allowed=True, **kwargs)


# ---------------------------------------------------------------------------
# Route-equivalent ingress for tests that drive ``stream_agent_loop`` directly.
#
# Production callers always hand the loop an authority built by the chat route.
# These fixtures build that same object with the same constructor from the same
# inputs (the last user message, owner, session, workspace, history, policy).
# Execution permission is an explicit marker argument, never inferred from an
# owner name, and nothing is granted beyond what the constructor derives from the
# message. Tests that need an unreachable tool must say so in their own setup.
# ---------------------------------------------------------------------------
import functools

import pytest


def _last_user_text(messages):
    for message in reversed(messages or ()):
        if isinstance(message, dict) and message.get("role") == "user":
            content = message.get("content")
            if isinstance(content, list):
                return "\n".join(p.get("text", "") for p in content if isinstance(p, dict))
            return content if isinstance(content, str) else ""
    return ""


def route_equivalent_authority(args, kwargs, *, execution=False, capabilities=()):
    """The authority the route would build for the message, plus, only when the test
    declares ``relevant_tools``, the production resolver's grants for exactly those tools.

    A test that names its executable tool set (tool-routing, recovery, transport and
    fallback tests) is not testing authorization; the resolver still decides what each
    named tool receives (low-risk grants, sensitive operations approvable only,
    execution tools only with the explicit flag). Nothing outside that set is added.
    """
    import json
    import os
    from dataclasses import replace
    from backend.agent.capabilities import resolve_capabilities
    from src.tool_policy import ToolPolicy
    # Diagnostic switches (never set in normal runs): G08_FIXTURE_STRICT=1 drops the declared
    # tool grants and the extra web family so the tests that depend on them can be listed;
    # G08_FIXTURE_LOG=<file> records every input and every tool the fixture had to add.
    strict = os.environ.get("G08_FIXTURE_STRICT") == "1"
    if strict:
        capabilities = ()
    authority = _route_authority(args, kwargs, execution=execution, capabilities=capabilities)
    declared = None if strict else kwargs.get("relevant_tools")
    base = {g.tool for g in authority.grants} | set(authority.approvable)
    log_path = os.environ.get("G08_FIXTURE_LOG")
    if log_path:
        messages = args[2] if len(args) > 2 else kwargs.get("messages")
        with open(log_path, "a") as handle:
            handle.write(json.dumps({
                "test": os.environ.get("PYTEST_CURRENT_TEST", ""),
                "message": _last_user_text(messages),
                "history": [m.get("content") for m in list(messages or ())[:-1]
                            if isinstance(m, dict) and m.get("role") == "user" and isinstance(m.get("content"), str)],
                "owner": kwargs.get("owner"), "workspace": kwargs.get("workspace"),
                "context": kwargs.get("client_runtime_context"), "execution": bool(execution),
                "capabilities": sorted(capabilities), "declared": sorted(declared or ()),
                "base_grants_or_approvable": sorted(base)}) + "\n")
    if declared:
        have = {g.tool for g in authority.grants}
        extra = resolve_capabilities(candidates=set(declared), policy=ToolPolicy(), execution_allowed=bool(execution))
        authority = replace(
            authority, grants=authority.grants + tuple(g for g in extra.grants if g.tool not in have),
            approvable=authority.approvable | extra.approvable)
    return authority


def _route_authority(args, kwargs, *, execution=False, capabilities=()):
    messages = args[2] if len(args) > 2 else kwargs.get("messages")
    return create_request_authority(
        _last_user_text(messages), owner=kwargs.get("owner"), session_id=kwargs.get("session_id"),
        workspace=kwargs.get("workspace"),
        # The route passes the conversation's earlier turns; the message list models them.
        history=getattr(kwargs.get("history_session"), "history", None) or list(messages or ())[:-1],
        active_document=bool(kwargs.get("active_document")),
        client_runtime_context=kwargs.get("client_runtime_context"),
        capabilities=set(capabilities) or None, execution_allowed=bool(execution))


def _install_route_ingress(monkeypatch, **options):
    import os
    import src.agent_loop as al
    if os.environ.get("G08_FIXTURE_NO_EXECUTION") == "1":  # diagnostic: which tests need execution
        options["execution"] = False
    real = al.stream_agent_loop

    @functools.wraps(real)
    def wrapper(*args, **kwargs):
        # Teacher, child and background runs receive their parent's authority from the caller in
        # production; a direct call here models that parent with the same route-equivalent object.
        if "request_authority" not in kwargs and "exact_approval" not in kwargs:
            kwargs["request_authority"] = route_equivalent_authority(args, kwargs, **options)
        return real(*args, **kwargs)

    monkeypatch.setattr(al, "stream_agent_loop", wrapper)


@pytest.fixture
def route_ingress_execution():
    """Marker fixture. A test that lists it models a validated execution-enabled ingress (agent mode, not
    plan mode, administrator or single-user owner), so ``route_ingress`` passes the explicit execution
    input as true for that test only. It does nothing on its own."""
    yield


@pytest.fixture
def route_ingress(request, monkeypatch):
    """A direct ``stream_agent_loop`` call receives the authority the chat route would build for the
    same message. Execution is off unless the test also lists ``route_ingress_execution``."""
    _install_route_ingress(monkeypatch, execution="route_ingress_execution" in request.fixturenames)


@pytest.fixture
def route_ingress_web(request, monkeypatch):
    """As ``route_ingress`` for a request the test declares web-capable (the route adds the
    search_browser family when browsing or discovery is explicit and Web is enabled). This is
    test-declared: the real route did not grant private_browser for these phrasings at Gate 07."""
    _install_route_ingress(monkeypatch, capabilities={"search_browser"},
                           execution="route_ingress_execution" in request.fixturenames)


# ---------------------------------------------------------------------------
# Compact engine: minimally sufficient authority for the contract under test.
# ---------------------------------------------------------------------------
def bound_inner_loop(inner, *, execution=True):
    """Run an undecorated loop (tests unwrap the decorators on purpose) under the authority the
    decorated entry point would have bound: the route-equivalent object for the same call.
    Without a bound authority the loop's schema filter is fail-closed and offers nothing."""
    from contextlib import aclosing
    from src.agent_runtime.authority import active_request_authority, bind_request_authority

    @functools.wraps(inner)
    async def run(*args, **kwargs):
        authority = kwargs.get("request_authority") or active_request_authority()
        if authority is None:
            authority = route_equivalent_authority(args, kwargs, execution=execution)
        with bind_request_authority(authority):
            async with aclosing(inner(*args, **kwargs)) as stream:
                async for chunk in stream:
                    yield chunk

    return run
