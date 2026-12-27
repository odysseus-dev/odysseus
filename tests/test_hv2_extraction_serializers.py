"""Usage serialization for the canonical engine."""
import pytest

from src.agent_runtime.round_usage import _usage_bucket, _usage_bucket_summary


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


def test_empty_and_missing_bucket_fields():
    assert _usage_bucket_summary([]) == {}
    assert _usage_bucket_summary([{}]) == {
        'input_tokens': 0, 'output_tokens': 0, 'total_tokens': 0,
        'usage_source': None, 'usage_buckets': [{}]}


def test_summary_preserves_routes_and_shallow_copy_contract():
    first, second = bucket(), bucket(round_num=3, endpoint_id='other', input_tokens=2,
                                     output_tokens=3, usage_source='estimated')
    first['extension'] = ['owned by caller']
    source = [first, second]
    summary = _usage_bucket_summary(source)
    assert (summary['input_tokens'], summary['output_tokens'], summary['total_tokens'], summary['usage_source']) == (9, 3, 12, 'mixed')
    assert [b['endpoint_id'] for b in summary['usage_buckets']] == ['fallback', 'other']
    assert summary['usage_buckets'] is not source
    assert summary['usage_buckets'][0] is not first
    first['model'] = 'later'
    assert summary['usage_buckets'][0]['model'] == 'answering-model'
    assert summary['usage_buckets'][0]['extension'] is first['extension']
