"""Provider failures end a canonical run as a failure, never as a completion.

Replaces the legacy agent-loop contracts "first round error has no success
completion" and "later round error stops after completed tool" (they patched
retired src.agent_loop seams): a rejected first round and an error after a
completed tool both settle as a failed terminal, keep the completed tool's
evidence, never emit success metrics or [DONE], and never invent an
empty-response answer.
"""
import json

import pytest

from tests.approval_security_helpers import security_admin  # noqa: F401  (fixture)
from tests.test_canonical_execution_candidate import DONE, call, event, frames, request, run


def _provider(monkeypatch, steps):
    from src import llm_core

    seen = []

    async def provider(url, model, messages, *, headers, **options):
        seen.append(model)
        step = steps[len(seen) - 1]
        if step == 'tool':
            for frame in frames(call('r1', 'read_file', {'path': 'input.txt'})):
                yield frame
            return
        status, prose = step
        if prose:
            yield event({'delta': prose})
        yield 'event: error\ndata: ' + json.dumps({'status': status, 'error': 'provider rejected request'}) + '\n\n'

    monkeypatch.setattr(llm_core, 'stream_llm', provider)
    return seen


def _options(security_admin):
    (security_admin / 'input.txt').write_text('bounded test evidence')
    options = request(security_admin, 'main', fallback_statuses={429, 500, 502, 503, 504}, fallback_on_empty=False)
    options['max_rounds'] = 3
    return options


def _no_success(chunks, events):
    assert any(chunk.startswith('event: error') for chunk in chunks), chunks
    assert DONE not in chunks
    assert not [e for e in events if e.get('type') == 'metrics']
    assert not any('empty response' in chunk.lower() for chunk in chunks)


@pytest.mark.parametrize('status', [400, 401, 404])
async def test_first_round_rejection_is_a_failure_without_completion(monkeypatch, security_admin, status):
    seen = _provider(monkeypatch, [(status, '')])
    chunks, events = await run(_options(security_admin))
    assert len(seen) == 1
    _no_success(chunks, events)


@pytest.mark.parametrize('status', [400, 500])
async def test_later_round_error_stops_after_the_completed_tool(monkeypatch, security_admin, status):
    seen = _provider(monkeypatch, ['tool', (status, 'partial second-round prose')])
    chunks, events = await run(_options(security_admin))
    assert len(seen) == 2
    _no_success(chunks, events)
    terminal = next(e['data'] for e in events if e.get('type') == 'agent_terminal')
    assert terminal['failed'] is True
    assert terminal['failure'] == {'status': status, 'message': f'Model request failed (HTTP {status})'}
    assert terminal['tool_events'][0]['tool'] == 'read_file'
    assert 'bounded test evidence' in terminal['tool_events'][0]['output']


@pytest.mark.parametrize(('status', 'expected'), [(503, 503), (429.9, None), ('bad', None), (True, None)])
async def test_terminal_failure_status_is_an_exact_http_status(monkeypatch, security_admin, status, expected):
    _provider(monkeypatch, ['tool', (status, '')])
    _, events = await run(_options(security_admin))
    failure = next(e['data'] for e in events if e.get('type') == 'agent_terminal')['failure']
    assert failure['status'] == expected
    assert failure['message'] == (f'Model request failed (HTTP {expected})' if expected else 'Model request failed')


async def test_standalone_greeting_has_no_tool_menu_or_fake_terminal_success(monkeypatch, security_admin):
    from src import llm_core

    requests = []

    async def provider(**options):
        requests.append(options)
        yield event({'delta': 'Hello, I am available.'})
        yield 'event: error\ndata: {"status":503,"error":"Fixture unavailable"}\n\n'

    monkeypatch.setattr(llm_core, 'stream_llm', provider)
    options = _options(security_admin)
    options['messages'] = [{'role': 'user', 'content': 'Hello!'}]
    chunks, events = await run(options)
    assert len(requests) == 1 and not requests[0]['tools']
    terminal = next(e['data'] for e in events if e.get('type') == 'agent_terminal')
    assert terminal['round_texts'] == ['Hello, I am available.']
    _no_success(chunks, events)


async def test_reasoning_only_provider_failure_has_no_successful_answer(monkeypatch, security_admin):
    from src import llm_core

    async def provider(**options):
        yield event({'delta': 'Reasoning without an answer.', 'thinking': True})
        yield 'event: error\ndata: {"status":503,"error":"Fixture unavailable"}\n\n'

    monkeypatch.setattr(llm_core, 'stream_llm', provider)
    chunks, events = await run(_options(security_admin))
    terminal = next(e['data'] for e in events if e.get('type') == 'agent_terminal')
    assert not any(terminal['round_texts'])
    assert terminal['usage_buckets'][0]['usage_source'] == 'estimated'
    _no_success(chunks, events)


@pytest.mark.parametrize('wrapped', [False, True])
async def test_provider_diagnostic_is_private_in_the_canonical_stream(
    monkeypatch, security_admin, wrapped,
):
    from src import llm_core

    diagnostic = 'fixture private upstream diagnostic'

    async def provider(**options):
        body = {'status': 503, 'error': diagnostic}
        prefix = 'event: error\n' if wrapped else ''
        yield prefix + event(body)

    monkeypatch.setattr(llm_core, 'stream_llm', provider)
    chunks, events = await run(_options(security_admin))
    _no_success(chunks, events)
    assert diagnostic not in ''.join(chunks)
    failure = next(e['data']['failure'] for e in events if e.get('type') == 'agent_terminal')
    assert failure == {'status': 503, 'message': 'Model request failed (HTTP 503)'}


async def test_fallback_notice_does_not_repeat_the_upstream_diagnostic(monkeypatch, security_admin):
    from src import llm_core

    diagnostic = 'fixture private primary diagnostic'

    async def provider(url, model, messages, **options):
        if url == 'http://fallback.test/v1':
            for frame in frames(answer='Fallback response.'):
                yield frame
        else:
            yield 'event: error\n' + event({'status': 503, 'error': diagnostic})

    monkeypatch.setattr(llm_core, 'stream_llm', provider)
    options = _options(security_admin)
    options['fallbacks'] = [('http://fallback.test/v1', 'fallback-model', {})]
    chunks, events = await run(options)
    notice, = [e for e in events if e.get('type') == 'fallback']
    assert notice['answered_by'] == 'fallback-model'
    assert notice['failures'][0]['status'] == 503
    assert diagnostic not in ''.join(chunks)
    assert DONE in chunks



async def test_provider_exception_text_stays_server_side(monkeypatch, security_admin):
    """SEC sanitizes a provider exception before the canonical engine sees it.

    llm_core._stream_failure_message gives the stream the exception type only,
    so the canonical error event and terminal failure carry no provider detail.
    """
    from src import llm_core

    secret = 'fixture-internal-detail https://user:token@provider.invalid/v1'

    async def provider(url, model, messages, *, headers, **options):
        raise RuntimeError(secret)
        yield  # pragma: no cover

    monkeypatch.setattr(llm_core, 'stream_llm', provider)
    chunks, events = await run(_options(security_admin))
    _no_success(chunks, events)
    assert secret not in ''.join(chunks)
    [error] = [json.loads(chunk.partition('data: ')[2]) for chunk in chunks if chunk.startswith('event: error')]
    assert secret not in error['error'] and 'RuntimeError' in error['error']
    failure = next(e['data']['failure'] for e in events if e.get('type') == 'agent_terminal')
    assert secret not in json.dumps(failure)
