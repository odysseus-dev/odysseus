"""Provider and request fixtures shared by the remaining streaming tests."""
import asyncio
import json
from dataclasses import replace

from src.agent_runtime.invocation import current_invocation


def _request(workspace, *, session, model="lifecycle-test", compact=True):
    from src.agent_runtime.authority import create_request_authority
    from src.agent_runtime.runtime_selection import COMPACT_PREVIEW_MODE
    from src.tool_policy import ToolPolicy
    from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
    from src.turn_contract import resolve_full_inventory_contract

    schema = next(s for s in FUNCTION_TOOL_SCHEMAS
                  if s["function"]["name"] == "read_file")
    policy = ToolPolicy()
    contract = resolve_full_inventory_contract(schemas=[schema], policy=policy)
    if compact:
        contract = replace(contract, selection_mode=COMPACT_PREVIEW_MODE)
    context = {"surface": "odysseus-native", "terminal_agent": True,
               "unattended_mode": True}
    authority = create_request_authority(
        "Read input.txt in the workspace.", owner="alice", session_id=session,
        workspace=str(workspace), client_runtime_context=context)
    return {
        "endpoint_url": "http://test", "model": model,
        "messages": [{"role": "user", "content": "Read input.txt in the workspace."}],
        "headers": {}, "turn_contract": contract, "session_id": session,
        "owner": "alice", "disabled_tools": set(), "tool_policy": policy,
        "workspace": str(workspace), "client_runtime_context": context,
        "max_rounds": 1, "request_authority": authority,
    }




def _client_for(payloads, trace, *, block_model=None, block_after_payload=None,
                failure_model=None, barrier=None, block_entered=None):
    from src.agent_runtime.authority import active_request_authority
    from src.agent_runtime.journal import current_journal
    from src.turn_contract import active_turn_contract

    def record(model, event):
        trace.append((model, event, asyncio.current_task(), active_request_authority(),
                      active_turn_contract(), current_journal(), current_invocation()))

    class Response:
        def __init__(self, model):
            self.model = model

        async def __aenter__(self):
            record(self.model, "response_enter")
            return self

        async def __aexit__(self, *args):
            record(self.model, "response_exit")

        def raise_for_status(self):
            pass

        async def aiter_lines(self):
            if barrier is not None:
                await barrier.wait()
            if self.model == failure_model:
                raise RuntimeError("provider stream failed")
            if self.model == block_model:
                if block_entered is not None:
                    block_entered.set()
                await asyncio.Event().wait()
            payload = payloads.get(self.model)
            if payload is None:
                yield 'data: ' + json.dumps({"choices": [{"delta": {"content": "done"}}]})
            else:
                yield 'data: ' + json.dumps({"choices": [{"delta": payload}]})
            if self.model == block_after_payload:
                await asyncio.Event().wait()
            yield "data: [DONE]"

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            record(None, "client_enter")
            return self

        async def __aexit__(self, *args):
            record(None, "client_exit")

        def stream(self, method, url, **kwargs):
            model = kwargs["json"]["model"]
            return Response(model)

    return Client
