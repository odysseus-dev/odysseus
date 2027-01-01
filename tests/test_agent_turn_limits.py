"""At the step or tool-call limit the model still says what it has."""
import json

import pytest

from tests.approval_security_helpers import security_admin  # noqa: F401
from tests.test_canonical_execution_candidate import call, frames, request, run, script


def read(number):
    return frames(call(f'read-{number}', arguments={'path': f'{number}.txt'}))


async def turn(monkeypatch, workspace, *rounds, **limits):
    for number in range(4):
        (workspace / f'{number}.txt').write_text(f'content {number}')
    requests = script(monkeypatch, list(rounds))
    _, events = await run({**request(workspace, 'main'), **limits})
    stops = [event for event in events if event.get('type') == 'rounds_exhausted']
    text = [event.get('content') for event in events if event.get('type') == 'final_response']
    reads = [event for event in events if event.get('type') == 'tool_output']
    return requests, stops, text, reads


@pytest.mark.parametrize('limits, reason, reads_run', [
    ({'max_rounds': 2}, 'Reached the step limit (2)', 2),
    ({'max_rounds': 9, 'max_tool_calls': 1}, 'Reached the tool call limit (1)', 1),
])
async def test_a_limit_ends_with_an_answer(monkeypatch, security_admin, limits, reason, reads_run):
    requests, stops, text, reads = await turn(
        monkeypatch, security_admin, read(0), read(1), frames(answer='Two files read, one is open.'), **limits)
    assert [stop['reason'] for stop in stops] == [reason]
    assert len(reads) == reads_run and 'Two files read, one is open.' in text[-1]
    last = requests[-1][0]
    assert reason in json.dumps(last['messages'][-1])
    assert last['tools'] == requests[0][0]['tools']  # a local model keeps what it has read


async def test_a_call_in_the_last_round_is_not_run(monkeypatch, security_admin):
    _, stops, text, reads = await turn(monkeypatch, security_admin, read(0), read(1), max_rounds=1)
    assert len(stops) == len(reads) == 1
    assert 'Reached the step limit (1) before I had an answer.' in text[-1]


async def test_no_extra_round_below_the_limit(monkeypatch, security_admin):
    requests, stops, _, _ = await turn(monkeypatch, security_admin, read(0), frames(answer='Done.'), max_rounds=2)
    assert len(requests) == 2 and not stops


async def test_the_statistics_of_an_answer_have_its_time(monkeypatch, security_admin):
    script(monkeypatch, [frames(answer='Hello.')])
    _, events = await run(request(security_admin, 'main'))
    metrics = next(event['data'] for event in events if event.get('type') == 'metrics')
    assert metrics['response_time'] >= 0 and metrics['rounds'] == 1
