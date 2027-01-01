"""One address is enough to use the released Ajax Router; explicit settings still win."""
import json

import pytest

from src import spec_router


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for name in ("ROUTER_URL", "ROUTER_MODEL", "THINK_ROUTER", "THINK_MODEL", "THINK_QUESTION", "THINK_MIN_P"):
        monkeypatch.delenv(f"ODYSSEUS_SPEC_{name}", raising=False)


def test_nothing_runs_without_an_address():
    assert spec_router.think_router_enabled() is False


def test_address_alone_uses_both_released_adapters(monkeypatch):
    monkeypatch.setenv("ODYSSEUS_SPEC_ROUTER_URL", "http://router.test")
    assert spec_router.router_model() == "ajax-router"
    assert spec_router.think_router_enabled() is True
    sent = {}

    class Reply:
        def read(self, *_):
            return json.dumps({"answers": {"thinking": {
                "choice": "math_logic", "probabilities": {"math_logic": 0.9, "direct": 0.1}}}}).encode()

    def fake(request, timeout=None):
        sent.update(json.loads(request.data))
        return Reply()

    monkeypatch.setattr(spec_router.urllib.request, "urlopen", fake)
    decision = spec_router.route_thinking("What is 17 times 23?")
    assert sent["model"] == "ajax-think-router"
    assert set(sent["questions"]["thinking"]["criteria"]) == {
        "math_logic", "tricky_planning", "explain_or_weigh", "trap_question", "direct"}
    assert decision["think"] is True and decision["kind"] == "math_logic"


def test_other_router_keeps_thinking_off(monkeypatch):
    monkeypatch.setenv("ODYSSEUS_SPEC_ROUTER_URL", "http://router.test")
    monkeypatch.setenv("ODYSSEUS_SPEC_ROUTER_MODEL", "my-router")
    assert spec_router.think_router_enabled() is False
    monkeypatch.setenv("ODYSSEUS_SPEC_THINK_ROUTER", "1")
    assert spec_router.think_router_enabled() is True
    assert spec_router.think_router_model() == "my-router"
    assert spec_router._think_question() == "binary"


def test_thinking_can_be_switched_off(monkeypatch):
    monkeypatch.setenv("ODYSSEUS_SPEC_ROUTER_URL", "http://router.test")
    monkeypatch.setenv("ODYSSEUS_SPEC_THINK_ROUTER", "0")
    assert spec_router.think_router_enabled() is False
