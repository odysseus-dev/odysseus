"""Private enrollment and prepared input for the held foreground D13 path."""
from __future__ import annotations

import asyncio
from contextlib import aclosing, contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from hashlib import sha256
import json
from typing import TYPE_CHECKING, Callable
from uuid import uuid4

import httpx

from .runtime_selection import is_compact_preview_contract

if TYPE_CHECKING:
    from .durability.contracts import PreparedRequestV1
    from .durability.sources import SourceReferenceV1
    from .durability.store import ExecutionStore


@dataclass(frozen=True)
class D13Provider:
    """The supported scripted endpoint contract, including its exact counter."""

    url: str
    model: str
    context_window: int | None
    output_reserve: int
    transport: httpx.MockTransport = field(repr=False)
    count_input: Callable[[bytes], int | None] = field(repr=False)

    @property
    def input_budget(self) -> int | None:
        if (type(self.context_window) is not int or self.context_window <= 0
                or type(self.output_reserve) is not int or self.output_reserve <= 0):
            return None
        return max(0, self.context_window - self.output_reserve)


@dataclass(frozen=True)
class D13Enrollment:
    """Server-side selection for one authenticated session and prepared turn."""

    store: ExecutionStore
    owner: str
    session_id: str
    provider: D13Provider
    turn_contract: object
    protected: tuple[SourceReferenceV1, ...] = ()


@dataclass
class _Offer:
    enrollment: D13Enrollment
    task: asyncio.Task
    available: bool = True


_OFFER: ContextVar[_Offer | None] = ContextVar("live_d13_offer", default=None)


@contextmanager
def enroll_live_d13(enrollment: D13Enrollment):
    """Offer one ingress in the exact HTTP route task. Startup never calls this."""
    task = asyncio.current_task()
    if task is None or _OFFER.get() is not None:
        from .durability.contracts import Conflict

        raise Conflict("D13 requires a new foreground ingress scope")
    offer = _Offer(enrollment, task)
    token = _OFFER.set(offer)
    try:
        yield
    finally:
        offer.available = False
        _OFFER.reset(token)


def claim_live_d13() -> D13Enrollment | None:
    offer = _OFFER.get()
    if offer is None:
        return None
    if not offer.available or asyncio.current_task() is not offer.task:
        from .durability.contracts import Conflict

        raise Conflict("D13 ingress enrollment is unavailable")
    offer.available = False
    return offer.enrollment


@dataclass(frozen=True)
class D13Request:
    enrollment: D13Enrollment
    source: SourceReferenceV1
    session_incarnation: str
    content: str
    project_id: str | None = None

    @property
    def prepared(self) -> PreparedRequestV1:
        from .durability.contracts import PreparedRequestV1

        cohort = self.enrollment
        provider = cohort.provider
        contract = cohort.turn_contract
        binding = {"source": asdict(self.source), "http_incarnation": self.session_incarnation,
                   "project": self.project_id, "protected": [asdict(ref) for ref in cohort.protected],
                   "endpoint": provider.url, "contract": contract.audit(), "schemas": contract.schema_json}
        return PreparedRequestV1(
            self.source.message_id,
            sha256(json.dumps(binding, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest(),
            "main-wrapped-compact" if is_compact_preview_contract(contract) else "main",
            model=provider.model, max_tokens=provider.output_reserve, max_rounds=1,
            context_length=provider.context_window,
        )


async def stream_prepared_d13(http_request, cohort, session_manager, session, identity, content):
    """Seal the selected HTTP turn, commit its occurrence, and enter the held root."""
    from core.models import ChatMessage
    from src import agent_runs, shutdown
    from src.model_profiles import tool_schema_profile
    from src.tool_approvals import tool_approval_store
    from src.tool_policy import build_effective_tool_policy
    from src.tool_security import blocked_tools_for_owner, owner_is_admin_or_single_user
    from .authority import request_authority_for_http
    from .canonical_selection import candidate_configured
    from .durability.contracts import Conflict
    from .effect_log import EffectLog
    from .invocation import ExecutionInvocation, InvocationBudget
    from .invocation_holder import ExecutionInvocationHolder
    from .journal import ActionJournal
    from .project_authority import session_project_id, verify_project_membership

    if shutdown.is_shutting_down():
        raise asyncio.CancelledError
    if not candidate_configured():
        raise Conflict("D13 candidate is dormant")
    if (cohort.turn_contract is None or any(
            name.startswith("mcp__") for name in cohort.turn_contract.offered)):
        raise Conflict("D13 requires a selected local tool contract")
    with cohort.store.inspect_snapshot() as connection:
        project_id = session_project_id(connection, cohort.session_id)
        if project_id is not None:
            verify_project_membership(connection, cohort.owner, project_id, cohort.session_id)
    policy = build_effective_tool_policy(disabled_tools=blocked_tools_for_owner(cohort.owner),
                                         last_user_message=content)
    authority = request_authority_for_http(
        http_request, content, owner=cohort.owner, session_id=cohort.session_id,
        execution_allowed=owner_is_admin_or_single_user(cohort.owner),
        policy=policy, project_id=project_id,
    )
    with agent_runs.track_hv2_turn(cohort.session_id):
        message = ChatMessage("user", content, metadata={"interaction_mode": "agent"})
        source = session_manager.add_d13_user_message(session, message, identity, authority, cohort.store)
        request = D13Request(cohort, source, identity[1], content, project_id)
        retired = tool_approval_store.retire_for_session(owner=cohort.owner, session_id=cohort.session_id)
        admission = cohort.store.admit(authority, source.message_incarnation, request.prepared)
        provider = cohort.provider
        journal = ActionJournal(effects=EffectLog(uuid4().hex, directory=cohort.store.evidence.directory))
        invocation = ExecutionInvocation(
            journal, authority, endpoint_url=provider.url, model=provider.model,
            schema_profile=tool_schema_profile(provider.model),
            selection_mode=cohort.turn_contract.selection_mode, workload="foreground",
            budget=InvocationBudget(max_tokens=provider.output_reserve, max_rounds=1,
                                    context_length=provider.context_window),
        )
        holder = ExecutionInvocationHolder(cohort.store, admission, invocation, d13_request=request)
        async with aclosing(consume_live_d13(holder, session_manager, policy=policy,
                                             retired_approval_taint=bool(retired))) as stream:
            async for chunk in stream:
                yield chunk


async def consume_live_d13(holder, session_manager, *, policy, retired_approval_taint=False):
    """Consume the existing completion gate and publish only an acknowledged result."""
    from core.models import ChatMessage
    from .canonical_adapter import stream_main_candidate
    from .canonical_engine import event
    from .canonical_selection import candidate_enabled, enroll_held_invocation
    from .completion import with_completion_gate
    from .durability.contracts import Conflict

    request = holder.d13_request
    cohort = request.enrollment
    provider = cohort.provider

    async def run(endpoint_url, model, messages, *, owner, session_id, workspace, turn_contract,
                  max_tokens, max_rounds, context_length, workload, tool_policy,
                  external_untrusted_context_seen):
        async with aclosing(stream_main_candidate(dict(locals()))) as stream:
            async for chunk in stream:
                yield chunk

    stream = with_completion_gate(run, holder=holder)
    events = []
    answer = ""
    with enroll_held_invocation(holder):
        # A server selection with the candidate switched off is still a refusal.
        if not candidate_enabled():
            async with holder.scoped_body():
                raise Conflict("D13 candidate is dormant")
        async with aclosing(stream(
            provider.url, provider.model, [{"role": "user", "content": request.content}],
            owner=cohort.owner, session_id=cohort.session_id, workspace=None,
            turn_contract=cohort.turn_contract, max_tokens=provider.output_reserve,
            max_rounds=1, context_length=provider.context_window, workload="foreground",
            tool_policy=policy, external_untrusted_context_seen=retired_approval_taint,
        )) as execution:
            async for chunk in execution:
                events.append(chunk)
                if not chunk.startswith("data: {"):
                    continue
                payload = json.loads(chunk[6:])
                if payload.get("type") == "final_response":
                    answer = payload.get("content", "")
                elif "delta" in payload and not payload.get("thinking"):
                    answer += payload["delta"]

    decision = holder.completion_decision
    if decision is None or not decision.can_complete or not answer.strip():
        # Preserve genuine approval/clarification cards from the existing gate.
        holder.refuse_d13_completion()
        for chunk in events:
            if chunk.startswith("data: {") and json.loads(chunk[6:]).get("type") == "ask_user":
                yield chunk
        if decision is not None and not decision.can_complete:
            yield event({"type": "completion_decision", "data": decision.to_dict()})
        else:
            raise Conflict("D13 completion did not produce an answer")
        return
    await holder.complete_and_finalize(
        decision=decision, decision_ref="d13_completion", session_manager=session_manager,
        message=ChatMessage("assistant", answer), result_key=uuid4().hex,
    )
    for chunk in events:
        yield chunk
    yield "data: [DONE]\n\n"
