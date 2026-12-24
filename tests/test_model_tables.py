"""Prices and context windows of models that do not report them."""
import re
from pathlib import Path

import pytest

from src.model_context import KNOWN_CONTEXT_WINDOWS, budget_context_for_model, _lookup_known
from src.model_pricing import MODEL_PRICING, estimate_cost_usd

JS = (Path(__file__).resolve().parent.parent / "static/js/chatRenderer.js").read_text(encoding="utf-8")


def _browser_table():
    body = JS.split("const MODEL_INFO = {", 1)[1].split("\n}", 1)[0]
    rows = re.findall(r"'([^']+)':\s*\{ input: ([\d.]+),\s*output: ([\d.]+),\s*ctx: (\d+) \}", body)
    return {name: (float(i), float(o), int(ctx)) for name, i, o, ctx in rows}


@pytest.mark.parametrize("model, window, price", [
    ("claude-opus-5-6", 1_000_000, 24.0), ("anthropic.claude-opus-5-6", 1_000_000, 24.0),
    ("anthropic/claude-opus-5.6", 1_000_000, 24.0), ("claude-sonnet-5-6", 1_000_000, 12.0),
    ("claude-fable-5-1", 1_000_000, 60.0), ("claude-fable-5-2", 1_000_000, 48.0),
    ("claude-haiku-5-5", 1_000_000, 0.6), ("claude-haiku-4-5-20251001", 200_000, 6.0),
    ("anthropic/claude-opus-4.6", 1_000_000, 30.0), ("claude-opus-4-20250514", 200_000, 90.0),
    ("gpt-6.3-astra", 1_050_000, 48.0), ("openai/gpt-6.2-sol", 1_050_000, 12.0), ("gpt-6-luna", 1_050_000, 0.6),
    ("gpt-5.4", 1_050_000, 17.5), ("gpt-5.4-mini", 400_000, 5.25), ("gpt-5-2025-08-07", 400_000, 11.25),
    ("gpt-5.1-codex", 400_000, 11.25),
])
def test_current_models_have_their_real_window_and_price(model, window, price):
    assert _lookup_known(model) == window
    assert estimate_cost_usd(model, 1_000_000, 1_000_000, "https://api.example.com/v1") == pytest.approx(price)


def test_agent_mode_scales_its_history_to_these_windows(monkeypatch):
    monkeypatch.setattr("src.model_context._configured_endpoint_kind", lambda url: "api")
    assert budget_context_for_model("https://api.example.com/v1/messages", "claude-opus-5-6") == 1_000_000


def test_browser_and_server_agree():
    browser = _browser_table()
    assert {name: row[:2] for name, row in browser.items()} == {name: MODEL_PRICING[name] for name in browser}
    shared = browser.keys() & KNOWN_CONTEXT_WINDOWS.keys()
    assert len(shared) > 60
    assert {n: browser[n][2] for n in shared} == {n: KNOWN_CONTEXT_WINDOWS[n] for n in shared}
