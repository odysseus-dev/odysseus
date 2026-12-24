"""Route request context trimming, observed through the real agent loop.

The per-candidate request builder applies the candidate model's own context
budget to the messages sent to the provider. These tests pin which messages
survive for a given soft budget and runtime context window. The shared
compactor retains the most recent prior history that fits before dropping
all prior messages. Use one fixed estimator in both the request diagnostics
and the compactor so the snapshots are independent of tokenizer availability.
"""
import pytest

from tests.approval_security_helpers import security_admin
from tests.test_canonical_execution_candidate import frames, request, run, script
from src.prompt_security import UNTRUSTED_CONTEXT_POLICY


FINAL_USER = "Please explain how the deployment pipeline handles rollbacks in detail."


def _history(turns=8):
    messages = []
    for i in range(turns):
        messages.append({"role": "user", "content": f"user-{i} " + "u" * 500})
        messages.append({"role": "assistant", "content": f"assistant-{i} " + "a" * 500})
    messages.append({"role": "user", "content": FINAL_USER})
    return messages


async def _provider_request(monkeypatch, workspace, *, budget, window=None):
    monkeypatch.setattr("src.tool_index.get_tool_index", lambda: None)
    monkeypatch.setattr("backend.agent.prompt_tools.configured_prompt", lambda *_, **_options: "S" * 1200)
    monkeypatch.setattr("src.model_context.budget_context_for_model", lambda *_args, **_kwargs: 128000)
    monkeypatch.setattr("src.settings.get_setting", lambda key, default=None:
                        budget if key == "agent_input_token_budget" else default)

    def estimate(msgs):
        return sum(len(str(m.get("content", ""))) // 4 + 4 for m in msgs)

    monkeypatch.setattr("src.model_context.estimate_tokens", estimate)
    monkeypatch.setattr("src.context_compactor.estimate_tokens", estimate)
    monkeypatch.setattr("src.generation_budget.estimate_tokens", estimate)
    seen = script(monkeypatch, [frames(answer="Fixture answer.")])
    options = request(workspace, "main", defer_context_shaping=True, relevant_tools=set())
    options.update(messages=_history(), context_length=4096, max_rounds=1, turn_contract=None,
                   client_runtime_context={"model_context_window": window} if window else None)
    chunks, _ = await run(options)
    assert len(seen) == 1, chunks
    return seen[0][0]


def _is_clock(message):
    return str(message["content"]).startswith("[Context \N{EM DASH} current date/time")


def _shape(messages):
    return [(message["role"], message["content"][:11].strip()) for message in messages
            if message["role"] != "system" and not _is_clock(message)]


def _expected_shape(first_prior_turn):
    return [item for i in range(first_prior_turn, 8)
            for item in (("user", f"user-{i} uuuu"), ("assistant", f"assistant-{i}"))] + [
        ("user", "Please expl"),
    ]


@pytest.mark.parametrize("budget, window, first_prior_turn", [
    (1500, None, 5),           # tight soft budget keeps a suffix of complete turns
    (0, None, 0),             # nonpositive soft budget disables trimming
    (100000, None, 0),        # roomy budget keeps all eight turns
    (100000, 3000, 6),        # the smaller runtime context window limits retention
])

async def test_provider_request_history_survives_per_budget(monkeypatch, security_admin,
                                                             budget, window, first_prior_turn):
    provider = await _provider_request(monkeypatch, security_admin, budget=budget, window=window)

    assert _shape(provider["messages"]) == _expected_shape(first_prior_turn)
    assert [_is_clock(message) for message in provider["messages"]].count(True) == 1
    assert all("_protected" not in message for message in provider["messages"])
    assert provider["messages"][-1]["content"] == FINAL_USER


async def test_trimmed_request_keeps_system_context(monkeypatch, security_admin):
    provider = await _provider_request(monkeypatch, security_admin, budget=1500)

    assert provider["messages"][0]["role"] == "system"
    assert any(message["role"] == "system" and message["content"].startswith(UNTRUSTED_CONTEXT_POLICY)
               and "S" * 1200 in message["content"]
               for message in provider["messages"])


async def test_context_window_caps_the_candidate_output_allowance(monkeypatch, security_admin):
    provider = await _provider_request(monkeypatch, security_admin, budget=100000, window=3000)

    assert 0 < provider["max_tokens"] < 3000
