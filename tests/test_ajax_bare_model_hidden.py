import pytest

from routes.model_routes import _openai_model_ids


@pytest.mark.parametrize("served, shown", [
    (["ajax-without-adapter", "Ajax"], ["Ajax"]),
    (["ajax-without-adapter"], ["ajax-without-adapter"]),
    (["llama", "llama-style"], ["llama", "llama-style"]),
])
def test_ajax_without_its_adapter_is_not_offered(served, shown):
    assert _openai_model_ids({"data": [{"id": name} for name in served]}) == shown
