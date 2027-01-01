"""Visible answers after a tool round.

The provider stream readers must deliver the whole visible answer for each
documented response shape and keep reasoning in its own channel. The
persisted assistant message must match what canonical turns streamed: a
Markdown code fence is display text there, while tool-call markup is not.
"""
import json

import pytest

from src import llm_core
from tests.approval_security_helpers import security_admin  # noqa: F401
from tests.test_canonical_execution_candidate import request, run
from tests.test_hv2_canonical_provider_wire import (  # noqa: F401
    PROVIDERS, ScriptedClient, _anthropic_round, _ollama_round, _openai_round, _sse, candidate_and_offline)

ANSWER = "Both files contain local evidence. Résumé: 日本語 ✓ done."


def _o(delta, finish=None, **extra):
    return _sse({"choices": [{"index": 0, "delta": delta, "finish_reason": finish}], **extra})


def _split(text, size=3):
    return [text[i:i + size] for i in range(0, len(text), size)]


OPENAI_SHAPES = {
    "plain": [_o({"role": "assistant"}), *[_o({"content": p}) for p in _split(ANSWER)], _o({}, "stop"), "data: [DONE]"],
    "content_with_finish": [_o({"content": ANSWER}, "stop"), "data: [DONE]"],
    "content_finish_usage": [_o({"content": ANSWER}, "stop", usage={"prompt_tokens": 5, "completion_tokens": 9}),
                             "data: [DONE]"],
    "usage_trailer": [_o({"content": ANSWER}), _o({}, "stop"),
                      _sse({"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 9}}), "data: [DONE]"],
    "reasoning_then_content": [_o({"reasoning_content": "thinking"}), _o({"reasoning": "more"}),
                               _o({"content": ANSWER}), _o({}, "stop"), "data: [DONE]"],
    "inline_think": [_o({"content": "<think>private"}), _o({"content": " plan</think>"}),
                     _o({"content": "\n\n" + ANSWER}), _o({}, "stop"), "data: [DONE]"],
    "inline_think_split_tag": [_o({"content": "<thi"}), _o({"content": "nk>x</th"}), _o({"content": "ink>" + ANSWER}),
                               _o({}, "stop"), "data: [DONE]"],
    "mistral_blocks": [_o({"content": [{"type": "thinking", "thinking": [{"type": "text", "text": "hm"}]},
                                       {"type": "text", "text": ANSWER}]}), _o({}, "stop"), "data: [DONE]"],
    "leading_whitespace": [_o({"content": "\n\n"}), _o({"content": ANSWER}), _o({}, "stop"), "data: [DONE]"],
    "im_end_tail": [_o({"content": ANSWER}), _o({"content": "<|im_end|>"}), _o({}, "stop"), "data: [DONE]"],
    "null_tool_calls": [_o({"content": ANSWER, "tool_calls": None}), _o({}, "stop"), "data: [DONE]"],
    "harmony": [_o({"content": "<|channel|>analysis<|message|>reason<|end|><|start|>assistant<|channel|>final"
                               "<|message|>" + ANSWER + "<|return|>"}), _o({}, "stop"), "data: [DONE]"],
    "harmony_split": [*[_o({"content": p}) for p in _split(
        "<|channel|>analysis<|message|>reason<|end|><|start|>assistant<|channel|>final<|message|>" + ANSWER, 4)],
        _o({}, "stop"), "data: [DONE]"],
    "eof_after_stop": [_o({"content": ANSWER}), _o({}, "stop")],
}


def _anthropic_answer(thinking):
    frames = [{"type": "message_start", "message": {"model": "claude-fixture", "usage": {"input_tokens": 7}}}]
    index = 0
    if thinking:
        frames += [{"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
                   {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "x"}},
                   {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "s"}},
                   {"type": "content_block_stop", "index": 0}]
        index = 1
    frames += [{"type": "content_block_start", "index": index, "content_block": {"type": "text", "text": ""}},
               *[{"type": "content_block_delta", "index": index, "delta": {"type": "text_delta", "text": p}}
                 for p in _split(ANSWER)],
               {"type": "content_block_stop", "index": index},
               {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 3}},
               {"type": "message_stop"}]
    return [_sse(f) for f in frames]


def _ollama_answer(thinking):
    lines = []
    if thinking:
        lines.append(json.dumps({"model": "q", "message": {"role": "assistant", "content": "", "thinking": "x"},
                                 "done": False}))
    lines += [json.dumps({"model": "q", "message": {"role": "assistant", "content": p}, "done": False})
              for p in _split(ANSWER)]
    lines.append(json.dumps({"model": "q", "message": {"role": "assistant", "content": ""}, "done": True,
                             "done_reason": "stop", "prompt_eval_count": 3, "eval_count": 4}))
    return lines


CASES = [("openai", name) for name in OPENAI_SHAPES] + [
    ("anthropic", "text"), ("anthropic", "thinking_then_text"), ("ollama", "content"), ("ollama", "thinking_then_content")]


@pytest.mark.parametrize("provider,shape", CASES)
async def test_answer_after_tool_round_is_fully_visible_without_reasoning(monkeypatch, security_admin, provider, shape):
    url, model = PROVIDERS[provider]
    source = security_admin / "input.txt"
    source.write_text("first local evidence")
    calls = [{"id": "call-a", "arguments": json.dumps({"path": str(source)})}]
    if provider == "openai":
        first, answer = _openai_round(calls), OPENAI_SHAPES[shape]
    elif provider == "anthropic":
        first, answer = _anthropic_round(calls), _anthropic_answer("thinking" in shape)
    else:
        first, answer = _ollama_round(calls), _ollama_answer("thinking" in shape)
    client = ScriptedClient([first, answer])
    monkeypatch.setattr(llm_core, "_get_http_client", lambda: client)
    options = request(security_admin, "main")
    options.update(endpoint_url=url, model=model, max_rounds=3,
                   messages=[{"role": "user", "content": "Read the file."}])
    chunks, events = await run(options, "main")
    finals = [e.get("content") for e in events if e.get("type") == "final_response"]
    visible = "".join(e.get("delta", "") for e in events if e.get("type") is None and not e.get("thinking"))
    errors = [c for c in chunks if c.startswith("event: error")]
    assert not errors and not finals
    assert visible.strip() == ANSWER
    reasoning = "".join(e.get("delta", "") for e in events if e.get("type") is None and e.get("thinking"))
    if provider == "openai" and shape in {"reasoning_then_content", "inline_think", "inline_think_split_tag",
                                          "mistral_blocks", "harmony", "harmony_split"}:
        assert reasoning


from tests.test_hv2_active_runtime_qualification import (  # noqa: E402,F401
    _build_env, _login, _post_chat_stream, _seed_instance, _tool_call_frames, _uvicorn_server, provider)

LONG = "\n\n".join(f"Paragraph {i}: " + " ".join(f"item{i}-{j} has value {i * 97 + j * 13}" for j in range(40)) + "."
                   for i in range(12))
SHELL = "Run this yourself:\n\n```bash\nls -la\n```"
MARKDOWN = "## Summary\n\n- first item\n- second item\n\n```python\nprint('ok')\n```\n\n| a | b |\n|---|---|\n| 1 | 2 |"


def _c(delta, finish=None, **extra):
    return {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}], **extra}


INGRESS = {
    "plain": (ANSWER, [*[_c({"content": p}) for p in _split(ANSWER)], _c({}, "stop")]),
    "content_finish_usage": (ANSWER, [_c({"content": ANSWER}, "stop", usage={"prompt_tokens": 5, "completion_tokens": 9})]),
    "reasoning_then_content": (ANSWER, [_c({"reasoning_content": "secret plan"}), _c({"content": ANSWER}), _c({}, "stop")]),
    "inline_think": (ANSWER, [_c({"content": "<think>secret plan</think>"}), _c({"content": ANSWER}), _c({}, "stop")]),
    "harmony_split": (ANSWER, [*[_c({"content": p}) for p in _split(
        "<|channel|>analysis<|message|>secret plan<|end|><|start|>assistant<|channel|>final<|message|>" + ANSWER, 5)],
        _c({}, "stop")]),
    "mistral_blocks": (ANSWER, [_c({"content": [{"type": "thinking", "thinking": [{"type": "text", "text": "secret plan"}]},
                                                {"type": "text", "text": ANSWER}]}), _c({}, "stop")]),
    "long": (LONG, [*[_c({"content": p}) for p in _split(LONG, 37)], _c({}, "stop")]),
    "markdown": (MARKDOWN, [*[_c({"content": p}) for p in _split(MARKDOWN, 7)], _c({}, "stop")]),
    "shell_fence": (SHELL, [_c({"content": SHELL}), _c({}, "stop")]),
    "spanish": ("Aquí tienes tus notas: no hay ninguna todavía.",
                [_c({"content": "Aquí tienes tus notas: no hay ninguna todavía."}), _c({}, "stop")]),
}


@pytest.mark.parametrize("shape", INGRESS)
def test_persisted_answer_matches_the_streamed_answer(tmp_path, provider, shape):
    import sqlite3
    from contextlib import closing

    import httpx

    expected, frames = INGRESS[shape]
    data_dir = tmp_path / "f10"
    env = _build_env(data_dir, activate=False)
    _seed_instance(data_dir, provider.base_url, env=env)
    responses = [_tool_call_frames("list-call", "manage_notes", {"action": "list"}), frames]
    provider.scripts["f10"] = lambda _record: responses.pop(0)
    with _uvicorn_server(data_dir, env, provider_ports=(provider.port,)) as (base_url, _proc, _log):
        with httpx.Client(timeout=30.0) as alice:
            _login(alice, base_url, "alice", "AlicePassword123!")
            _, events, raw = _post_chat_stream(alice, base_url, {
                "session": "s-alice", "mode": "agent", "message": "[case:f10] What notes do I have?"})
    outputs = [e for e in events if isinstance(e, dict) and e.get("type") == "tool_output"]
    finals = [e.get("content") for e in events if isinstance(e, dict) and e.get("type") == "final_response"]
    metrics = next(e["data"] for e in events if isinstance(e, dict) and e.get("type") == "metrics")
    with closing(sqlite3.connect(data_dir / "app.db")) as db:
        [saved] = db.execute("SELECT content FROM chat_messages WHERE session_id='s-alice' AND role='assistant' "
                             "ORDER BY rowid DESC LIMIT 1").fetchone()
    assert outputs and outputs[0].get("execution_attempted")
    streamed = "".join(e.get("delta", "") for e in events
                       if isinstance(e, dict) and e.get("type") is None and not e.get("thinking"))
    assert not finals and metrics["completion_decision"]["can_complete"] is True
    assert saved == expected == streamed.strip()
    assert "secret plan" not in raw


def test_executed_textual_tool_markup_is_not_persisted(tmp_path, provider):
    import sqlite3
    from contextlib import closing

    import httpx

    data_dir = tmp_path / "markup"
    env = _build_env(data_dir, activate=False)
    _seed_instance(data_dir, provider.base_url, env=env)
    call = '<tool_call>{"name": "manage_notes", "arguments": {"action": "list"}}</tool_call>'
    responses = [[_c({"content": "Checking your notes." + call}), _c({}, "stop")],
                 [_c({"content": "You have no notes yet."}), _c({}, "stop")]]
    provider.scripts["f10"] = lambda _record: responses.pop(0)
    with _uvicorn_server(data_dir, env, provider_ports=(provider.port,)) as (base_url, _proc, _log):
        with httpx.Client(timeout=30.0) as alice:
            _login(alice, base_url, "alice", "AlicePassword123!")
            _, events, _raw = _post_chat_stream(alice, base_url, {
                "session": "s-alice", "mode": "agent", "message": "[case:f10] What notes do I have?"})
    assert [e.get("execution_attempted") for e in events
            if isinstance(e, dict) and e.get("type") == "tool_output"] == [True]
    with closing(sqlite3.connect(data_dir / "app.db")) as db:
        [saved] = db.execute("SELECT content FROM chat_messages WHERE session_id='s-alice' AND role='assistant' "
                             "ORDER BY rowid DESC LIMIT 1").fetchone()
    assert "<tool_call" not in saved and "manage_notes" not in saved
    assert saved.endswith("You have no notes yet.")


@pytest.mark.parametrize("engine,tool_events,kept", [
    ({"canonical_engine_candidate": True}, None, True),
    ({"canonical_engine_candidate": True}, [{"tool": "bash"}], True),
    ({"clean_v3_preview": True}, [{"tool": "get_workspace"}], True),
    ({"canonical_engine_candidate": False}, [{"tool": "bash"}], False),
    ({}, [{"tool": "bash"}], False),
    # Chat mode: no tools offered, so a fence is the answer itself.
    ({}, None, True),
    ({"canonical_engine_candidate": False}, None, True),
])
def test_persistence_keeps_markdown_fences_unless_a_tool_ran(engine, tool_events, kept):
    from types import SimpleNamespace

    from routes.chat_helpers import save_assistant_response

    metrics = {"model": "m", **engine}
    if tool_events:
        metrics["tool_events"] = tool_events

    def persisted(text):
        saved = []
        save_assistant_response(SimpleNamespace(model="m", history=[]), SimpleNamespace(save_sessions=lambda: None),
                                "s1", text, metrics, append_message=saved.append)
        return saved[0].content

    examples = "Example:\n\n```python\nprint('ok')\n```\n\n```bash\nls -la\n```"
    assert persisted(examples) == (examples if kept else "Example:")
    for markup in (
        '<tool_call>{"name": "x", "arguments": {}}</tool_call>',
        '[TOOL_CALL]{"name": "x", "arguments": {}}[/TOOL_CALL]',
        '<invoke name="x"></invoke>',
        '{"type": "function", "function": {"name": "x", "arguments": "{}"}}',
    ):
        assert persisted("Done." + markup) == "Done."
