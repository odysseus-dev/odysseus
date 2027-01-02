"""A malformed provider row must not hide its valid neighboring models."""
import pytest

from src.model_discovery import ModelDiscovery


@pytest.mark.parametrize('wrapped', [False, True], ids=['bare', 'openai'])
@pytest.mark.parametrize('invalid_id', [None, '', 0, False, [], {}, 42, True, ['bad'], {'bad': 'id'}])
def test_discovery_keeps_valid_models_beside_invalid_ids(monkeypatch, wrapped, invalid_id):
    discovery = ModelDiscovery('fixture')
    rows = [{'id': '/valid-model'}, {'id': invalid_id}, 'not a row', None, {'id': 'second-model'}]
    payload = {'data': rows} if wrapped else rows

    class Response:
        is_success = True
        def json(self):return payload

    monkeypatch.setattr('src.model_discovery.httpx.get', lambda *_args, **_kwargs: Response())
    monkeypatch.setattr(discovery, '_fingerprint_provider', lambda *_:'fixture')
    result = discovery._check_port('fixture', 8080)
    assert result is not None
    assert result['models'] == ['/valid-model', 'second-model']
    assert result['models_display'] == ['valid-model', 'second-model']
    assert result['provider'] == 'fixture'


def test_strata_is_not_taken_for_llama_cpp(monkeypatch):
    """Strata answers /props like llama-server does."""
    answers = {
        '/v1/models': {'object': 'list', 'data': [{'id': 'qwen4-35b-a3b-compact', 'object': 'model', 'owned_by': 'strata'}]},
        '/props': {'default_generation_settings': {'n_ctx': 65536}, 'total_slots': 8},
    }

    class Response:
        def __init__(self, url):
            self.answer = answers.get(url.removeprefix('http://fixture:8080'))
            self.is_success = self.answer is not None
        def json(self):return self.answer

    monkeypatch.setattr('src.model_discovery.httpx.get', lambda url, **_kwargs: Response(url))
    assert ModelDiscovery('fixture')._check_port('fixture', 8080)['provider'] == 'strata'
    answers['/v1/models']['data'][0]['owned_by'] = 'llamacpp'
    assert ModelDiscovery('fixture')._check_port('fixture', 8080)['provider'] == 'llamacpp'


@pytest.mark.parametrize('payload', [{'data': [{'id': 42}]}, [{'id': ['bad']}], {'data': []}])
def test_discovery_with_no_valid_ids_stays_unavailable(monkeypatch, payload):
    class Response:
        is_success = True
        def json(self):return payload
    monkeypatch.setattr('src.model_discovery.httpx.get', lambda *_args, **_kwargs:Response())
    assert ModelDiscovery('fixture')._check_port('fixture',8080) is None
