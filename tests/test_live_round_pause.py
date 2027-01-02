"""Live one-use round checkpoints at a finite interactive step limit."""
import asyncio
import json
import unittest
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from src.agent_runtime.round_pause import RoundPause, extend
from tests.approval_security_helpers import security_admin  # noqa: F401
from tests.test_canonical_execution_candidate import call, frames, request, script
from tests.test_foreground_model_routing import _RouteRequest, _chat_stream_endpoint

ROOT = Path(__file__).resolve().parents[1]


def _args():
    return dict(owner="alice", session="s", workspace="/repo", run_id="current")


class LiveRoundTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.run = SimpleNamespace(run_id="current")
        self.account_ok = True
        self.authority = SimpleNamespace(
            bound_to=lambda owner, session_id, workspace:
                (owner, session_id, workspace) == ("alice", "s", "/repo"),
            owner_is_current=lambda: self.account_ok,
        )
        self.pause = RoundPause("s", self.authority, lambda: self.run, timeout=1)

    async def test_two_extensions_and_duplicate_click(self):
        old = None
        for _ in range(2):
            with self.pause.checkpoint() as token:
                self.assertNotEqual(token, old)
                self.assertFalse(extend(old, **_args()))
                waiting = asyncio.create_task(anext(self.pause.wait()))
                await asyncio.sleep(0)
                self.assertFalse(waiting.done())
                self.assertTrue(extend(token, **_args()))
                self.assertFalse(extend(token, **_args()))
                self.assertTrue(await waiting)
                old = token

    async def test_invalid_context_does_not_consume_checkpoint(self):
        with self.pause.checkpoint() as token:
            for field in _args():
                self.assertFalse(extend(token, **(_args() | {field: "different"})))
            self.assertFalse(extend("fabricated", **_args()))
            self.assertTrue(extend(token, **_args()))

    async def test_revoked_account(self):
        with self.pause.checkpoint() as token:
            self.account_ok = False
            self.assertFalse(extend(token, **_args()))
            self.assertEqual([], [v async for v in self.pause.wait()])

    async def test_run_replaced_before_resume(self):
        with self.pause.checkpoint() as token:
            self.assertTrue(extend(token, **_args()))
            self.run = SimpleNamespace(run_id="new")
            self.assertEqual([], [v async for v in self.pause.wait()])

    async def test_expiry(self):
        self.pause.timeout = 0.01
        with self.pause.checkpoint() as token:
            self.assertFalse(any([v async for v in self.pause.wait()]))
            self.assertFalse(extend(token, **_args()))

    async def test_cancel_cleans_up(self):
        issued = asyncio.get_running_loop().create_future()

        async def consume():
            with self.pause.checkpoint() as token:
                issued.set_result(token)
                async for _ in self.pause.wait():
                    pass

        task = asyncio.create_task(consume())
        token = await issued
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(extend(token, **_args()))

    async def test_no_active_run(self):
        self.run = None
        with self.pause.checkpoint() as token:
            self.assertIsNone(token)


def _read(number):
    return frames(call(f'read-{number}', arguments={'path': f'{number}.txt'}))


async def _live_turn(monkeypatch, root, rounds, *, extend_count=0, **options):
    for number in range(5):
        (root / f'{number}.txt').write_text(f'content {number}')
    requests = script(monkeypatch, list(rounds))
    run = SimpleNamespace(run_id="current")
    from src.agent_runtime.authority import create_request_authority

    authority = create_request_authority(
        'Inspect the workspace files.', owner='alice', session_id='candidate',
        workspace=str(root),
    )
    pause = RoundPause('candidate', authority, lambda: run, timeout=2)
    state = {'extensions': 0}

    async def consume():
        from contextlib import aclosing
        from src.agent_loop import stream_agent_loop
        from src.agent_runtime.canonical_selection import candidate_enrollment

        chunks = []
        with candidate_enrollment():
            async with aclosing(stream_agent_loop(**{**options, 'round_pause': pause})) as stream:
                async for chunk in stream:
                    chunks.append(chunk)
                    if chunk.startswith('data: {'):
                        event = json.loads(chunk[6:])
                        if event.get('type') == 'round_pause':
                            if state['extensions'] < extend_count:
                                assert extend(
                                    event['checkpoint'], run_id=run.run_id,
                                    session='candidate', owner='alice',
                                    workspace=str(root),
                                )
                                state['extensions'] += 1
        return chunks

    chunks = await consume()
    events = [json.loads(chunk[6:]) for chunk in chunks
              if chunk.startswith('data: {')]
    return requests, events


async def test_finite_cap_pauses_and_extends_the_same_run(monkeypatch, security_admin):
    options = {**request(security_admin, 'main'), 'max_rounds': 2,
               'client_runtime_context': {}}
    requests, events = await _live_turn(
        monkeypatch, security_admin, [_read(0), _read(1), _read(2), frames(answer='Done.')],
        extend_count=1, **options,
    )
    pauses = [e for e in events if e.get('type') == 'round_pause']
    ends = [e for e in events if e.get('type') == 'round_pause_end']
    assert len(pauses) == 1 and pauses[0]['rounds'] == 2 and pauses[0]['increment'] == 2
    assert [end['resumed'] for end in ends] == [True]
    assert not any(e.get('type') == 'rounds_exhausted' for e in events)
    assert len(requests) == 4
    # Original history is kept across the pause: the tool result from round one
    # is still in the model input of the first post-extension round.
    post_pause_messages = json.dumps(requests[2][0]['messages'])
    assert 'content 0' in post_pause_messages and 'content 1' in post_pause_messages


async def test_no_extension_times_out_at_the_cap(monkeypatch, security_admin):
    options = {**request(security_admin, 'main'), 'max_rounds': 2,
               'client_runtime_context': {}}
    requests, events = await _live_turn(
        monkeypatch, security_admin, [_read(0), _read(1), frames(answer='Stopped.')],
        extend_count=0, **options,
    )
    assert [e['resumed'] for e in events if e.get('type') == 'round_pause_end'] == [False]
    assert any(e.get('type') == 'rounds_exhausted' for e in events)
    assert len(requests) == 3


async def test_each_checkpoint_extends_once_across_two_caps(monkeypatch, security_admin):
    options = {**request(security_admin, 'main'), 'max_rounds': 2,
               'client_runtime_context': {}}
    requests, events = await _live_turn(
        monkeypatch, security_admin,
        [_read(0), _read(1), _read(2), _read(3), frames(answer='Done.')],
        extend_count=2, **options,
    )
    pauses = [e for e in events if e.get('type') == 'round_pause']
    assert [(e['rounds'], e['increment']) for e in pauses] == [(2, 2), (4, 2)]
    assert len({e['checkpoint'] for e in pauses}) == 2
    assert [e['resumed'] for e in events if e.get('type') == 'round_pause_end'] == [True, True]
    assert len(requests) == 5
    assert not any(e.get('type') == 'rounds_exhausted' for e in events)


async def test_tool_budget_is_not_extended_by_the_pause(monkeypatch, security_admin):
    options = {**request(security_admin, 'main'), 'max_rounds': 2,
               'max_tool_calls': 2, 'client_runtime_context': {}}
    requests, events = await _live_turn(
        monkeypatch, security_admin, [_read(0), _read(1), frames(answer='Stopped.')],
        extend_count=1, **options,
    )
    assert not any(e.get('type') == 'round_pause' for e in events)
    assert any(e.get('type') == 'rounds_exhausted' for e in events)


async def test_extension_keeps_the_original_cumulative_tool_budget(monkeypatch, security_admin):
    options = {**request(security_admin, 'main'), 'max_rounds': 2,
               'max_tool_calls': 3, 'client_runtime_context': {}}
    requests, events = await _live_turn(
        monkeypatch, security_admin,
        [_read(0), _read(1), _read(2), _read(3), frames(answer='Stopped.')],
        extend_count=1, **options,
    )
    assert [e['rounds'] for e in events if e.get('type') == 'round_pause'] == [2]
    assert any(e.get('type') == 'rounds_exhausted'
               and 'tool call limit (3)' in e.get('reason', '') for e in events)
    reads = [e for e in events if e.get('type') == 'tool_output']
    assert len(reads) == 3


async def test_unattended_turn_does_not_pause(monkeypatch, security_admin):
    options = {**request(security_admin, 'main'), 'max_rounds': 2}
    requests, events = await _live_turn(
        monkeypatch, security_admin, [_read(0), _read(1), frames(answer='Stopped.')],
        extend_count=1, **options,
    )
    assert not any(e.get('type') == 'round_pause' for e in events)
    assert any(e.get('type') == 'rounds_exhausted' for e in events)


async def test_uncapped_turn_never_pauses(monkeypatch, security_admin):
    options = {**request(security_admin, 'main'), 'max_rounds': None,
               'client_runtime_context': {}}
    requests, events = await _live_turn(
        monkeypatch, security_admin, [_read(0), frames(answer='Done.')],
        extend_count=1, **options,
    )
    assert not any(e.get('type') == 'round_pause' for e in events)
    assert len(requests) == 2


@pytest.mark.asyncio
async def test_chat_stream_forwards_round_pause_events(monkeypatch):
    captured = {}
    chunks = [
        f'data: {json.dumps({"type": "round_pause", "rounds": 2, "increment": 2, "checkpoint": "tok", "seconds": 300})}\n\n',
        f'data: {json.dumps({"type": "round_wait"})}\n\n',
        f'data: {json.dumps({"type": "round_pause_end", "resumed": True})}\n\n',
        f'data: {json.dumps({"delta": "Done."})}\n\n',
        'data: [DONE]\n\n',
    ]
    endpoint = _chat_stream_endpoint(monkeypatch, "agent", captured, agent_chunks=chunks)
    response = await endpoint(_RouteRequest("agent"))
    sent = [chunk async for chunk in response.body_iterator]
    events = [json.loads(chunk[6:]) for chunk in sent
              if isinstance(chunk, str) and chunk.startswith("data: {")]
    assert [e['type'] for e in events if e.get('type', '').startswith('round')] == [
        'round_pause', 'round_wait', 'round_pause_end']


class _FakeRequest:
    def __init__(self, *, headers=None, form=None, token=False):
        self.headers = headers or {}
        self._form = form or {}
        self.state = SimpleNamespace(
            current_user="alice", api_token=token, api_token_owner="alice",
            api_token_scopes=["chat"],
        )

    async def form(self):
        return self._form


def _extend_endpoint(monkeypatch, run, pause):
    from routes import chat_routes

    async def keep_session_open():
        with pause.checkpoint():
            await asyncio.Event().wait()

    token = None

    async def wait_for_token():
        nonlocal token
        task = asyncio.create_task(keep_session_open())
        await asyncio.sleep(0)
        # Pull the issued token from the registry without consuming it.
        from src.agent_runtime.round_pause import _pending
        while not _pending:
            await asyncio.sleep(0)
        token = next(iter(_pending))
        return task, token

    router = chat_routes.setup_chat_routes(
        session_manager=SimpleNamespace(get_session=lambda sid: None),
        chat_handler=SimpleNamespace(),
        chat_processor=SimpleNamespace(),
        memory_manager=SimpleNamespace(),
        research_handler=SimpleNamespace(),
        upload_handler=SimpleNamespace(),
    )
    endpoint = next(route.endpoint for route in router.routes
                    if route.path == "/api/chat/extend/{session_id}")
    monkeypatch.setattr(chat_routes, "is_delegated_credential", lambda request: False)
    monkeypatch.setattr(chat_routes, "is_internal_tool_request", lambda request: False)
    monkeypatch.setattr(chat_routes, "_verify_session_owner", lambda request, sid: "ident")
    monkeypatch.setattr(chat_routes, "effective_user", lambda request: "alice")
    monkeypatch.setattr(chat_routes, "_resolve_request_workspace",
                        lambda request, raw: (raw, ""))
    monkeypatch.setattr(chat_routes, "_resolve_persisted_session_workspace",
                        lambda request, sess, **kw: ("", ""))
    monkeypatch.setattr(chat_routes, "_default_request_workspace", lambda request: "")
    monkeypatch.setattr(chat_routes.agent_runs, "get_active_run", lambda sid: run)
    monkeypatch.setattr(chat_routes, "_verify_run_owner", lambda request, run: None)
    return endpoint, wait_for_token


@pytest.mark.asyncio
async def test_extend_endpoint_accepts_once_and_rejects_duplicates(monkeypatch):
    run = SimpleNamespace(run_id="current", owner="alice", session_id="s1",
                          session_identity="ident")
    authority = SimpleNamespace(
        bound_to=lambda owner, session_id, workspace:
            (owner, session_id, workspace) == ("alice", "s1", "/repo"),
        owner_is_current=lambda: True,
    )
    pause = RoundPause("s1", authority, lambda: run, timeout=5)
    endpoint, issue = _extend_endpoint(monkeypatch, run, pause)
    task, token = await issue()
    try:
        request_with_token = _FakeRequest(
            headers={"X-Odysseus-Run-Id": "current", "X-Odysseus-Checkpoint": token},
            form={"workspace": "/repo"},
        )
        assert await endpoint(request_with_token, "s1") == {"accepted": True}
        duplicate = _FakeRequest(
            headers={"X-Odysseus-Run-Id": "current", "X-Odysseus-Checkpoint": token},
            form={"workspace": "/repo"},
        )
        with pytest.raises(HTTPException) as error:
            await endpoint(duplicate, "s1")
        assert error.value.status_code == 409
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_extend_endpoint_rejects_workspace_change_without_consuming(monkeypatch):
    run = SimpleNamespace(run_id="current", owner="alice", session_id="s1",
                          session_identity="ident")
    authority = SimpleNamespace(
        bound_to=lambda owner, session_id, workspace:
            (owner, session_id, workspace) == ("alice", "s1", "/repo"),
        owner_is_current=lambda: True,
    )
    pause = RoundPause("s1", authority, lambda: run, timeout=5)
    endpoint, issue = _extend_endpoint(monkeypatch, run, pause)
    task, token = await issue()
    try:
        changed = _FakeRequest(
            headers={"X-Odysseus-Run-Id": "current", "X-Odysseus-Checkpoint": token},
            form={"workspace": "/other"},
        )
        with pytest.raises(HTTPException) as error:
            await endpoint(changed, "s1")
        assert error.value.status_code == 409
        accepted = _FakeRequest(
            headers={"X-Odysseus-Run-Id": "current", "X-Odysseus-Checkpoint": token},
            form={"workspace": "/repo"},
        )
        assert await endpoint(accepted, "s1") == {"accepted": True}
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_frontend_continue_extends_live_run_not_a_synthetic_turn():
    chat = (ROOT / "static/js/chat.js").read_text(encoding="utf-8")
    assert "function _roundCheckpoint(event, sid, runId)" in chat
    assert "/api/chat/extend/" in chat
    assert "'X-Odysseus-Checkpoint': event.checkpoint" in chat
    assert "'X-Odysseus-Round-Pause': '1'" in chat
    assert "You had to stop before finishing. The task is not complete." not in chat
    assert "json.type === 'round_pause' || json.type === 'round_pause_end'" in chat
    assert "json.type === 'round_wait'" in chat
    assert "round_pause" in chat and "rounds_exhausted" in chat
