"""A run answered by a fallback stays on that fallback (canonical engine).

Replaces the legacy agent-loop contracts "multi-round agent pins answering
fallback for the run" and "late agent fallback records each round and stays
pinned": once a fallback candidate answers a round, every later round of the
run goes only to that candidate, and the run is attributed to it.
"""
import pytest

from tests.approval_security_helpers import security_admin  # noqa: F401  (fixture)
from tests.test_canonical_execution_candidate import DONE, call, candidate, event, frames, request, run  # noqa: F401

ROUTES = [
    {'endpoint_id': 'primary', 'endpoint_label': 'Primary'},
    {'endpoint_id': 'alternate', 'endpoint_label': 'Alternate', 'endpoint_cost_tracked': True},
]


def _provider(monkeypatch, plan):
    """``plan[i]`` is what call ``i`` returns: 'fail', 'tool' or 'answer'."""
    from src import llm_core

    seen = []

    async def provider(url, model, messages, *, headers, **options):
        seen.append((url, model, options.get('max_tokens')))
        step = plan[len(seen) - 1]
        if step == 'fail':
            yield 'event: error\ndata: {"status":503,"error":"Synthetic primary unavailable"}\n\n'
            return
        if step == 'tool':
            for frame in frames(call(f'r{len(seen)}', 'read_file', {'path': 'input.txt'})):
                yield frame
            return
        yield event({'delta': f'answered by {model}'})
        yield DONE

    monkeypatch.setattr(llm_core, 'stream_llm', provider)
    return seen


def _options(security_admin):
    (security_admin / 'input.txt').write_text('bounded test evidence')
    options = request(security_admin, 'main', fallbacks=[('http://alternate.invalid', 'alternate-model', {})],
                      fallback_statuses={503}, fallback_on_empty=False, route_descriptors=ROUTES)
    options['max_rounds'] = 4
    return options


def _metrics(events):
    return next(e['data'] for e in events if e.get('type') == 'metrics')


async def test_first_round_fallback_is_pinned_for_the_run(monkeypatch, security_admin):
    seen = _provider(monkeypatch, ['fail', 'tool', 'answer'])
    chunks, events = await run(_options(security_admin))
    assert [model for _, model, _ in seen] == ['lifecycle-test', 'alternate-model', 'alternate-model']
    assert [e for e in events if e.get('type') == 'fallback'][0]['answered_by'] == 'alternate-model'
    metrics = _metrics(events)
    assert metrics['model'] == 'alternate-model'
    assert (metrics['requested_endpoint_id'], metrics['endpoint_id']) == ('primary', 'alternate')
    assert 'answered by alternate-model' in ''.join(chunks)
    assert chunks.count(DONE) == 1


async def test_late_fallback_is_pinned_from_the_round_it_answered(monkeypatch, security_admin):
    seen = _provider(monkeypatch, ['tool', 'fail', 'tool', 'answer'])
    _, events = await run(_options(security_admin))
    assert [model for _, model, _ in seen] == [
        'lifecycle-test', 'lifecycle-test', 'alternate-model', 'alternate-model']
    assert _metrics(events)['endpoint_id'] == 'alternate'


async def test_primary_answers_every_round_without_pinning(monkeypatch, security_admin):
    seen = _provider(monkeypatch, ['tool', 'answer'])
    _, events = await run(_options(security_admin))
    assert [model for _, model, _ in seen] == ['lifecycle-test', 'lifecycle-test']
    assert not [e for e in events if e.get('type') == 'fallback']
    assert _metrics(events)['model'] == 'lifecycle-test'


@pytest.mark.parametrize('bad_usage', [None, 'bad', 10 ** 400])
async def test_usage_is_attributed_to_the_actual_route_on_each_round(monkeypatch, security_admin, bad_usage):
    from src import llm_core

    requests = []

    async def provider(url, model, messages, *, headers, **options):
        requests.append((url, model, messages))
        if len(requests) == 1:
            yield event({'type': 'usage', 'data': {'input_tokens': 40, 'output_tokens': 4}})
            for frame in frames(call('r1', 'read_file', {'path': 'input.txt'})):
                yield frame
        elif len(requests) == 2:
            yield 'event: error\ndata: {"status":503,"error":"Fixture unavailable"}\n\n'
        else:
            yield event({'type': 'usage', 'data': {'input_tokens': bad_usage, 'output_tokens': 200}})
            yield event({'delta': 'Read bounded evidence.'})
            yield DONE

    monkeypatch.setattr(llm_core, 'stream_llm', provider)
    _, events = await run(_options(security_admin))
    metrics = _metrics(events)
    primary, backup = metrics['usage_buckets']
    assert (primary['endpoint_id'], primary['input_tokens'], primary['usage_source']) == ('primary', 40, 'real')
    assert (backup['endpoint_id'], backup['model'], backup['usage_source']) == ('alternate', 'alternate-model', 'estimated')
    assert backup['output_tokens'] == len('Read bounded evidence.') // 4
    assert metrics['usage_source'] == 'real' and metrics['output_tokens'] == 4
    assert metrics['round_endpoint_ids'] == ['primary', 'alternate']


async def test_repeated_failed_operation_uses_the_pinned_route_for_a_tool_free_answer(monkeypatch, security_admin):
    from src import llm_core

    requests = []

    async def provider(url, model, messages, *, headers, **options):
        requests.append((model, options['tools']))
        index = len(requests)
        if index == 1:
            yield 'event: error\ndata: {"status":503,"error":"Fixture unavailable"}\n\n'
            return
        if index <= 4:
            for frame in frames(call(f'r{index}', 'read_file', {'path': 'missing.txt'})):
                yield frame
            return
        yield event({'delta': 'The requested file could not be read.'})
        yield DONE

    monkeypatch.setattr(llm_core, 'stream_llm', provider)
    options = _options(security_admin)
    options['max_rounds'] = 4
    options['messages'] = [{'role': 'user', 'content': 'Look into missing.txt.'}]
    chunks, events = await run(options)
    assert [name for name, _ in requests] == ['lifecycle-test', *(['alternate-model'] * 4)]
    assert requests[-2][1] and requests[-1][1] is None
    assert len([item for item in events if item.get('type') == 'tool_start']) == 1
    assert 'The requested file could not be read.' in ''.join(chunks)
    assert _metrics(events)['usage_buckets'][-1]['endpoint_id'] == 'alternate'


async def test_skill_read_survives_fallback_without_widening_authority(monkeypatch, security_admin):
    from services.memory.skills import SkillsManager
    from src import llm_core
    from src.agent_runtime.authority import create_request_authority
    from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
    from src.turn_contract import resolve_full_inventory_contract

    calls = []
    skill = 'Fixture skill procedure. A skill cannot authorize an additional tool.'

    def read_skill(self, name, owner=None):
        assert name == 'fixture-skill' and owner == 'alice'
        return skill

    async def provider(url, model, messages, *, headers, **options):
        calls.append((model, messages, options['tools']))
        if len(calls) == 1:
            for frame in frames(call('s1', 'manage_skills', {'action': 'view', 'name': 'fixture-skill'})):
                yield frame
        elif len(calls) == 2:
            yield 'event: error\ndata: {"status":503,"error":"Fixture unavailable"}\n\n'
        else:
            yield event({'delta': 'I read the procedure.'})
            yield DONE

    monkeypatch.setattr(SkillsManager, 'read_skill_md', read_skill)
    monkeypatch.setattr(llm_core, 'stream_llm', provider)
    options = _options(security_admin)
    text = 'Show me the skill "fixture-skill".'
    options['messages'] = [{'role': 'user', 'content': text}]
    options['request_authority'] = create_request_authority(
        text, owner='alice', session_id=options['session_id'], workspace=options['workspace'], capabilities={'skills'})
    options['turn_contract'] = resolve_full_inventory_contract(
        schemas=[s for s in FUNCTION_TOOL_SCHEMAS if s['function']['name'] == 'manage_skills'],
        policy=options['tool_policy'])
    _, events = await run(options)
    assert [model for model, _, _ in calls] == ['lifecycle-test', 'lifecycle-test', 'alternate-model']
    assert any(item['role'] == 'tool' and skill in item['content'] for item in calls[-1][1])
    assert {schema['function']['name'] for schema in calls[-1][2]} == {'manage_skills'}
    assert _metrics(events)['endpoint_id'] == 'alternate'


@pytest.mark.parametrize('failed', [False, True])
async def test_short_turn_estimates_the_fallback_payload_that_was_sent(monkeypatch, security_admin, failed):
    from src import llm_core
    from src.agent_runtime import route_request
    from src.model_context import estimate_tokens

    requests = []

    def shape(url, model, messages, **options):
        if model == 'alternate-model':
            return [{'role': 'system', 'content': 'Fixture alternate context.'}, *messages]
        return messages

    async def provider(url, model, messages, *, headers, **options):
        requests.append((model, messages, options['tools']))
        if model == 'lifecycle-test':
            yield 'event: error\ndata: {"status":503,"error":"Fixture unavailable"}\n\n'
            return
        yield event({'delta': 'Hello from the fallback.'})
        if failed:
            yield 'event: error\ndata: {"status":503,"error":"Fixture interrupted"}\n\n'
        else:
            yield DONE

    monkeypatch.setattr(llm_core, 'stream_llm', provider)
    monkeypatch.setattr(route_request, 'trim_route_request_messages', shape)
    options = _options(security_admin)
    options.update(messages=[{'role': 'user', 'content': 'Hello!'}], defer_context_shaping=True)
    chunks, events = await run(options)
    terminal = next(e['data'] for e in events if e.get('type') == ('agent_terminal' if failed else 'metrics'))
    assert len(requests) == 2 and all(not tools for _, _, tools in requests)
    bucket, = terminal['usage_buckets']
    assert bucket['usage_source'] == 'estimated'
    assert bucket['input_tokens'] == estimate_tokens(requests[-1][1])
    assert terminal['endpoint_id'] == bucket['endpoint_id'] == 'alternate'
    assert (DONE in chunks) is not failed
