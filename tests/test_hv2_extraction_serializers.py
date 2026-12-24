"""Usage serialization for the canonical engine."""
import pytest

from src.agent_runtime.round_usage import _usage_bucket


def bucket(**overrides):
    values = dict(round_num=2, model='answering-model', endpoint_id='fallback',
                  endpoint_label='Backup', endpoint_cost_tracked=False,
                  input_tokens=7, output_tokens=0, usage_source='real')
    values.update(overrides)
    return _usage_bucket(**values)


def test_exact_usage_bucket_representation():
    assert bucket() == {'round': 2, 'model': 'answering-model', 'endpoint_id': 'fallback',
                        'endpoint_label': 'Backup', 'endpoint_cost_tracked': False,
                        'input_tokens': 7, 'output_tokens': 0, 'usage_source': 'real'}


@pytest.mark.parametrize('tracked', [None, 0, '', 'false'])
def test_unknown_route_tracking_stays_absent(tracked):
    assert 'endpoint_cost_tracked' not in bucket(endpoint_cost_tracked=tracked)


def test_missing_negative_and_string_counts_keep_legacy_defaults():
    assert bucket(input_tokens=None, output_tokens=-5, usage_source='other')['input_tokens'] == 0
    assert bucket(output_tokens=-5)['output_tokens'] == 0
    assert bucket(output_tokens='8', usage_source='other')['output_tokens'] == 8
    assert bucket(usage_source='other')['usage_source'] == 'estimated'
