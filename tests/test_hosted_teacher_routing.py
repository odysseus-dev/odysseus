"""Known hosted providers keep hosted routing for Teacher selection."""

import pytest

from src import teacher_escalation


@pytest.mark.parametrize('url', [
    'https://api.kimi.com/coding/v1/chat/completions',
    'https://api.venice.ai/api/v1/chat/completions',
    'https://api.openai.com/v1',
])
def test_known_hosted_endpoint_is_not_self_hosted(url):
    assert teacher_escalation.is_self_hosted(url) is False


def test_local_endpoint_is_self_hosted():
    assert teacher_escalation.is_self_hosted('http://localhost:8000/v1') is True
