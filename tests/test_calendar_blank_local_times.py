import pytest

from src.tools.calendar import _normalize_local_event_times


@pytest.mark.parametrize('blank', [{}, None, '', '  ', {'date': '', 'time': ''}, {'date': None, 'time': ' '}])
@pytest.mark.parametrize('field', ['local_start', 'local_end'])
def test_blank_placeholder_means_not_provided(field, blank):
    out = _normalize_local_event_times({'action': 'list_calendars', field: blank})
    assert field not in out
    assert 'dtstart' not in out and 'dtend' not in out


def test_blank_local_start_keeps_explicit_dtstart():
    out = _normalize_local_event_times(
        {'action': 'create_event', 'local_start': {}, 'dtstart': '2026-10-06T09:00'})
    assert out['dtstart'] == '2026-10-06T09:00'


@pytest.mark.parametrize('bad', [{'date': '2026-10-06'}, 'tomorrow', 5])
def test_non_blank_malformed_value_still_rejected(bad):
    with pytest.raises(ValueError):
        _normalize_local_event_times({'local_start': bad})
