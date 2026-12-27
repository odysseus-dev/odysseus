"""Model-free harness that drives the real chat route and records the contract.

Gate 07 checkpoint G07-A. Only the session, context-building and inference
boundaries are stubbed (the pattern of ``tests/test_foreground_model_routing``).
Request admission, workspace vetting, lexical classification, effective tool
policy, request-authority creation, turn-contract resolution and the real tool
inventory are all unmodified production code. Nothing here injects capabilities,
fakes the resolver, executes a tool, or contacts a model, network or credential.

``run_route`` returns a ``RouteObservation`` holding what the real route handed
to the agent loop: the offered set (turn contract), the granted set (request
authority) and the denial sets. ``observe_loop_offer`` additionally feeds those
same objects into the real ``stream_agent_loop`` with a scripted provider and
records what the model would be offered in round one.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from types import SimpleNamespace

from src.turn_contract import canonical_tool
from src.agent_runtime.canonical_adapter import stream_application_turn

from tests.test_foreground_model_routing import _RouteRequest, _chat_stream_endpoint


@dataclass
class RouteObservation:
    case_id: str
    message: str
    workspace_sent: str
    workspace_bound: str
    web_search_form: str
    contract_present: bool
    compact_path: bool
    capabilities: list
    offered: list
    required: list
    unavailable: list
    granted: list
    approvable: list
    denied: list
    block_all: bool
    policy_blocked_offered: list
    disabled_tools: list
    loop_args: tuple = field(default=(), repr=False)
    loop_kwargs: dict = field(default_factory=dict, repr=False)

    # --- derived views -------------------------------------------------
    @property
    def offered_outside_authority(self) -> list:
        eligible = set(self.granted) | set(self.approvable)
        return sorted(t for t in self.offered if canonical_tool(t) not in eligible)

    @property
    def granted_not_offered(self) -> list:
        offered = {canonical_tool(t) for t in self.offered}
        return sorted(t for t in self.granted if t not in offered)

    def to_record(self) -> dict:
        return {
            "case": self.case_id,
            "message": self.message,
            "workspace_sent": bool(self.workspace_sent),
            "workspace_bound": bool(self.workspace_bound),
            "web_search_form": self.web_search_form,
            "contract_present": self.contract_present,
            "compact_path": self.compact_path,
            "capabilities": self.capabilities,
            "offered": self.offered,
            "required": self.required,
            "unavailable": self.unavailable,
            "granted": self.granted,
            "denied": self.denied,
            "block_all": self.block_all,
            "policy_blocked_offered": self.policy_blocked_offered,
            "approvable": self.approvable,
            "offered_outside_authority": self.offered_outside_authority,
            "granted_not_offered": self.granted_not_offered,
        }


async def run_route(
    monkeypatch,
    *,
    case_id: str,
    message: str,
    workspace: str = "",
    web_search: str = "false",
    allow_bash: str = "true",
    disabled_tools_setting=None,
    session_model: str = "selected-model",
    endpoint_url: str = "https://selected.example/v1",
    admin: bool = True,
    plan_mode: bool = False,
) -> RouteObservation:
    """Drive the registered ``/api/chat/stream`` handler to the loop boundary."""
    from routes import chat_routes
    from src import settings, tool_security

    captured: dict = {}
    endpoint = _chat_stream_endpoint(
        monkeypatch, "agent", captured, session_model=session_model, endpoint_url=endpoint_url)

    monkeypatch.setattr(chat_routes, "coerce_message_and_session",
                        lambda *args, **kwargs: (message, "session-1"))
    # Owner identity is not under test. Admin/single-user status is the product
    # configuration for the benchmark shape; per-row policy denials are recorded.
    monkeypatch.setattr(tool_security, "owner_is_admin_or_single_user", lambda owner: admin)
    monkeypatch.setattr("src.agent_runtime.authority.owner_is_admin_or_single_user", lambda owner: admin)
    if disabled_tools_setting is not None:
        monkeypatch.setattr(
            settings, "get_setting",
            lambda key, default=None: list(disabled_tools_setting)
            if key == "disabled_tools" else default)

    seen: dict = {}

    async def capture_agent(*args, **kwargs):
        seen["args"] = args
        seen["kwargs"] = kwargs
        yield 'data: {"delta":"captured"}\n\n'
        yield "data: [DONE]\n\n"

    monkeypatch.setattr("src.agent_runtime.canonical_adapter.stream_application_turn", capture_agent)

    request = _RouteRequest("agent")
    request._form["message"] = message
    request._form["allow_web_search"] = web_search
    request._form["allow_bash"] = allow_bash
    if plan_mode:
        request._form["plan_mode"] = "true"
    if workspace:
        request._form["workspace"] = workspace
    response = await endpoint(request)
    assert response.status_code == 200
    [chunk async for chunk in response.body_iterator]
    assert "kwargs" in seen, "the route never reached the agent loop"
    kwargs = seen["kwargs"]

    contract = kwargs.get("turn_contract")
    authority = kwargs.get("request_authority")
    policy = kwargs.get("tool_policy")
    offered = sorted(contract.offered) if contract is not None else []
    granted: list = []
    denied: list = []
    block_all = False
    if authority is not None:
        denied = sorted(authority.denied)
        block_all = bool(authority.block_all)
        granted = sorted(
            g.tool for g in authority.grants
            if not block_all and g.tool not in authority.denied)
    return RouteObservation(
        case_id=case_id,
        message=message,
        workspace_sent=workspace,
        workspace_bound=str(kwargs.get("workspace") or ""),
        web_search_form=web_search,
        contract_present=contract is not None,
        compact_path=kwargs.get("context_resolution") is not None,
        capabilities=sorted(contract.capabilities) if contract is not None else [],
        offered=offered,
        required=sorted(contract.required) if contract is not None else [],
        unavailable=sorted(contract.unavailable) if contract is not None else [],
        granted=granted,
        approvable=sorted(authority.approvable - authority.denied) if authority is not None else [],
        denied=denied,
        block_all=block_all,
        policy_blocked_offered=sorted(
            t for t in offered if policy is not None and policy.blocks(t)),
        disabled_tools=sorted(kwargs.get("disabled_tools") or ()),
        loop_args=seen["args"],
        loop_kwargs=kwargs,
    )


def make_workspace(tmp_path) -> str:
    """A disposable, vettable workspace holding only inert files."""
    root = tmp_path / "workspace"
    (root / "catalog").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "README.md").write_text("inert fixture\n")
    (root / "catalog" / "slug.py").write_text("def slug(s):\n    return s\n")
    return str(root)


# ---------------------------------------------------------------------------
# Loop leg: feed the route's own objects into the real coordinator.
# ---------------------------------------------------------------------------
@dataclass
class LoopObservation:
    provider_tools_by_round: list
    audit_offered_by_round: list
    dispatched: list          # (tool, content) that reached the inert executor
    tool_results: list        # (tool, blocked, failure_kind, exit_code) per tool_output event
    event_types: list
    loop_breakers: list
    audit_keys: list = field(default_factory=list)
    first_audit: dict = field(default_factory=dict)
    events: list = field(default_factory=list)


async def observe_loop(monkeypatch, obs: RouteObservation, calls_by_round: list, *, results=None) -> LoopObservation:
    """Run the real ``stream_agent_loop`` with the route's real kwargs.

    ``calls_by_round`` scripts the model: each element is a list of
    ``(tool, arguments)`` for that provider round; after the script the
    provider answers with plain text. Admission (authority, turn contract,
    resource binding, policy) is the real dispatcher. Only the innermost
    executor ``_execute_tool_block_impl`` is replaced by an inert recorder, so a
    wrong hypothesis can never run a tool.
    """
    import src.tool_execution as tool_execution

    # No embedding model, no network, no persistent vector store: the semantic
    # tool index is replaced by "unavailable". The contract, not retrieval,
    # fixes the offered set on contract turns.
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("TRANSFORMERS_OFFLINE", "1")
    import src.tool_index as tool_index
    monkeypatch.setattr(tool_index, "get_tool_index", lambda: None)
    import src.model_context as model_context
    monkeypatch.setattr(model_context, "_query_context_length", lambda *a, **k: (128_000, True))
    import src.llm_core as llm_core

    async def _no_provider_call(*args, **kwargs):
        raise RuntimeError("no provider call in this harness")

    monkeypatch.setattr(llm_core, "llm_call_async", _no_provider_call)

    dispatched: list = []

    async def _inert_impl(block, *args, **kwargs):
        dispatched.append((block.tool_type, block.content))
        return block.tool_type, {"output": (results or {}).get(canonical_tool(block.tool_type), "inert"), "exit_code": 0}

    monkeypatch.setattr(tool_execution, "_execute_tool_block_impl", _inert_impl)
    monkeypatch.setattr(tool_execution, "_owner_is_admin", lambda owner: True)

    provider_tools: list = []
    rounds = {"n": 0}

    async def provider(**kwargs):
        rounds["n"] += 1
        provider_tools.append(sorted(
            (t.get("function") or t).get("name", "") for t in (kwargs.get("tools") or [])))
        index = rounds["n"] - 1
        if index < len(calls_by_round) and calls_by_round[index]:
            calls = [
                {"id": f"c{index}-{i}", "name": name, "arguments": json.dumps(args)}
                for i, (name, args) in enumerate(calls_by_round[index])
            ]
            yield f'data: {json.dumps({"type": "tool_calls", "calls": calls})}\n\n'
        else:
            yield f'data: {json.dumps({"delta": "Stopped."})}\n\n'
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(llm_core, "stream_llm", provider)

    kwargs = dict(obs.loop_kwargs)
    # The registered route hands a superset of the public facade options
    # (including route descriptors) to the application adapter.
    chunks = [c async for c in stream_application_turn(*obs.loop_args, **kwargs)]
    events = []
    for chunk in chunks:
        if chunk.startswith("data: ") and not chunk.startswith("data: [DONE]"):
            try:
                events.append(json.loads(chunk[6:]))
            except ValueError:
                pass
    audits = [e for e in events if e.get("type") == "tool_routing_audit"]
    outputs = [e for e in events if e.get("type") in ("tool_output", "tool_result")]
    audit_keys = sorted(audits[0].keys()) if audits else []
    return LoopObservation(
        events=events,
        audit_keys=audit_keys,
        first_audit=audits[0] if audits else {},
        provider_tools_by_round=provider_tools,
        audit_offered_by_round=[sorted(a.get("offered_tools") or []) for a in audits],
        dispatched=dispatched,
        tool_results=[
            (e.get("tool"), e.get("blocked"), e.get("exit_code"),
             str(e.get("output") or e.get("error") or "")[:90])
            for e in outputs],
        event_types=[e.get("type") or ("delta" if "delta" in e else "?") for e in events],
        loop_breakers=[e.get("reason") for e in events if e.get("type") == "loop_breaker_triggered"],
    )
