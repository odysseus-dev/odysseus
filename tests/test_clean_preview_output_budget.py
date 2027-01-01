"""An explicit output budget must reach the model request, not a fixed 768-token cap."""
from contextlib import asynccontextmanager

import pytest

from src import clean_agent_preview
from src.tool_policy import ToolPolicy
from src.turn_contract import resolve_full_inventory_contract


class _Captured(Exception):
    pass


@pytest.mark.parametrize('requested', [512, 32768])
async def test_explicit_max_tokens_is_not_capped_at_768(monkeypatch, requested):
    captured = {}

    @asynccontextmanager
    async def fake_preview_model_response(client, endpoint_url, headers, request, recovery, omit_max_tokens=False):
        captured['max_tokens'] = request.get('max_tokens')
        raise _Captured()
        yield  # pragma: no cover

    monkeypatch.setattr(clean_agent_preview, 'preview_model_response', fake_preview_model_response)
    contract = resolve_full_inventory_contract(schemas=[], policy=ToolPolicy())
    stream = clean_agent_preview.stream_preview(
        endpoint_url='http://test', model='plain-test-model', messages=[{'role': 'user', 'content': 'Write a long story.'}],
        headers={}, turn_contract=contract, session_id='budget-test', owner='alice',
        disabled_tools=set(), tool_policy=ToolPolicy(), max_tokens=requested,
    )
    try:
        async for _ in stream:
            pass
    except _Captured:
        pass
    assert captured.get('max_tokens') == requested, captured
