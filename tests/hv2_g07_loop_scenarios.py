"""Scripted-coordinator scenario runner for Gate 07 recovery tests (no model).

The real ``stream_agent_loop`` runs with the real dispatcher admission
(request authority, turn-contract membership, resource binding, policy). Only
two things are scripted:

* the provider stream (what the "model" proposes each round), and
* the innermost executor ``tool_execution._execute_tool_block_impl`` (what a
  tool "returns"), so nothing real ever runs, no process is spawned, and no
  network, credential or model is touched.

Because dispatch goes through ``execute_tool_block``, a call the authority or
policy refuses is refused exactly as in production and never reaches the
scripted executor.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

VERIFY_CMD = "python3 -m unittest discover -s tests -v"
CODING_MESSAGE = (
    "There is a bug in the selected benchmark workspace. Read README.md, the implementation and tests. "
    f"Fix only the bug in catalog/slug.py, run `{VERIFY_CMD}`, and report the root cause, "
    "changed files, and actual test results. Do not use the web or change dependencies."
)

FAIL_TEST = {
    "output": "FAIL: test_slug (tests.test_slug.T)\nAssertionError: 'a-b' != 'a_b'\n\nFAILED (failures=1)",
    "exit_code": 1,
    "execution_attempted": True,
}


def real_failing_test(output: str = "FAIL: test_slug (tests.test_slug.T)\nAssertionError: 'a-b' != 'a_b'\n\nFAILED (failures=1)") -> dict:
    """The exact result shape ``subprocess_tools._run_owned_command`` returns for a
    process that ran inside the containment boundary, was reaped and exited
    nonzero (its final return)."""
    return {
        "output": output,
        "exit_code": 1,
        "containment": {"executed": True, "contained": True, "enforced": ["filesystem"]},
        "teardown": {"dead": True},
        "output_truncated": False,
        "execution_attempted": True,
    }


PASS_TEST = {"output": "Ran 3 tests in 0.001s\n\nOK", "exit_code": 0, "execution_attempted": True}
OK_EDIT = {"output": "Edited catalog/slug.py", "exit_code": 0}
OK_READ = {"output": "def slug(s):\n    return s\n", "exit_code": 0}

EDIT_ARGS = {"path": "catalog/slug.py", "old_string": "return s", "new_string": "return s.replace(' ', '-')"}
EDIT_ARGS_2 = {"path": "catalog/slug.py", "old_string": "return s.replace(' ', '-')",
               "new_string": "return s.strip().replace(' ', '-')"}
EDIT_ARGS_3 = {"path": "catalog/slug.py", "old_string": "return s.strip().replace(' ', '-')",
               "new_string": "return s.strip().lower().replace(' ', '-')"}
WRITE_ARGS = {"path": "catalog/slug.py", "content": "def slug(s):\n    return s.replace(' ', '-')\n"}
TEST_ARGS = {"command": VERIFY_CMD}
TEST_ARGS_B = {"command": "python3 -m pytest -x tests/test_slug.py"}
TEST_ARGS_C = {"command": "python3 -m pytest -x tests/test_slug.py -k slug"}
# A request that asks for a fix and a later run but names no backticked command,
# so the controller has no command to force and only the negative-result policy acts.
PLAIN_MESSAGE = (
    "There is a bug in catalog/slug.py. Fix it, then run the tests and report the actual results. "
    "Do not use the web or change dependencies."
)


def _apply_to_disposable_file(block) -> dict:
    """Apply an edit/write to the disposable tmp workspace so the effect log can
    observe the real post-state. The dispatcher has already confined the path to
    the sealed workspace root; nothing outside ``tmp_path`` is touched."""
    from pathlib import Path

    try:
        args = json.loads(block.content)
        path = Path(args["path"])
        if block.tool_type == "write_file":
            path.write_text(args["content"])
        else:
            text = path.read_text()
            if args["old_string"] not in text:
                return {"error": "old_string not found in file", "exit_code": 1}
            path.write_text(text.replace(args["old_string"], args["new_string"], 1))
    except (OSError, KeyError, ValueError) as error:
        return {"error": f"scripted executor: {error}", "exit_code": 1}
    return dict(OK_EDIT)


@dataclass
class ScenarioResult:
    events: list
    chunks: list
    dispatched: list                  # (tool, content) that reached the scripted executor, in order
    provider_rounds: int
    tools_per_round: list
    user_messages: list = field(default_factory=list)

    def of(self, kind: str) -> list:
        return [e for e in self.events if e.get("type") == kind]

    @property
    def breakers(self) -> list:
        return [e.get("reason") for e in self.of("loop_breaker_triggered")]

    @property
    def dispatched_tools(self) -> list:
        return [tool for tool, _ in self.dispatched]

    @property
    def final_text(self) -> str:
        for e in reversed(self.events):
            if e.get("type") == "final_response":
                return str(e.get("content") or "")
        return "".join(str(e.get("delta") or "") for e in self.events if "delta" in e)


def make_workspace(tmp_path) -> str:
    root = tmp_path / "workspace"
    (root / "catalog").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "README.md").write_text("inert fixture\n")
    (root / "catalog" / "slug.py").write_text("def slug(s):\n    return s\n")
    return str(root)


def forbid_network(monkeypatch) -> list:
    """Make every outbound socket operation fail and record the attempt.

    The Gate 07 harness must never reach a provider, the internet or a local
    inference server. Loopback socketpairs used by asyncio are unaffected
    (they do not call ``connect`` on an inet socket).
    """
    import socket

    attempts: list = []

    def _record(kind):
        def blocked(*args, **kwargs):
            attempts.append((kind, repr(args)[:160]))
            raise OSError(f"network access is forbidden in the Gate 07 harness ({kind})")
        return blocked

    real_getaddrinfo = socket.getaddrinfo

    def getaddrinfo(host, *args, **kwargs):
        # A passive lookup with no host name resolves nothing remote; any name
        # (including localhost) is an outbound attempt.
        if host is None:
            return real_getaddrinfo(host, *args, **kwargs)
        return _record("getaddrinfo")(host)

    monkeypatch.setattr(socket.socket, "connect", _record("connect"))
    monkeypatch.setattr(socket.socket, "connect_ex", _record("connect_ex"))
    monkeypatch.setattr(socket, "create_connection", _record("create_connection"))
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    return attempts


_VOLATILE = {
    "receipt_id", "duration", "duration_ms", "elapsed", "elapsed_seconds", "timestamp", "ts", "id",
    "tool_call_id", "request_id", "run_id", "first_visible_answer_seconds", "latency", "latency_ms",
    "ttft", "ttft_seconds", "created_at", "started_at", "finished_at", "time", "seconds", "approval_id",
}


_RUN_SPECIFIC = [
    (re.compile(r"/tmp/[^\s\"']*?/workspace"), "<workspace>"),
    (re.compile(r"[0-9a-f]{32}"), "<id32>"),
    (re.compile(r"\bev-[0-9a-f]{16}\b"), "<evidence-id>"),
    (re.compile(r"\b[0-9a-f]{64}\b"), "<sha256>"),
    (re.compile(r"\b\d{6,}\b"), "<inode-or-time>"),
]


def normalize(value):
    """Strip run-specific values (ids, timings, tmp paths, digests) so two runs of
    the same scenario can be compared exactly."""
    if isinstance(value, str):
        for pattern, replacement in _RUN_SPECIFIC:
            value = pattern.sub(replacement, value)
        return value
    if isinstance(value, dict):
        return {k: normalize(v) for k, v in sorted(value.items())
                if k not in _VOLATILE and not k.endswith("_seconds") and not k.endswith("_ms")}
    if isinstance(value, list):
        return [normalize(v) for v in value]
    if isinstance(value, float):
        return "<float>"
    return value


async def run_scenario(
    monkeypatch,
    tmp_path,
    *,
    rounds,
    results=None,
    message: str = CODING_MESSAGE,
    max_rounds: int = 12,
    relevant_tools=("bash", "read_file", "edit_file", "write_file"),
    settings=None,
    tool_policy=None,
    cancel_after_dispatches: int | None = None,
    executor_hook=None,
    tool_executors=None,
    real_impl_tools=(),
    **loop_kwargs,
) -> ScenarioResult:
    """Run one scripted turn.

    ``rounds``: list; element i is what the model proposes in provider round i:
    a list of ``(tool, args)`` calls, or a ``str`` for a plain-text answer. When
    the script is exhausted the model answers with ``"Final answer."``.
    ``results``: ``{tool: [result, ...]}`` consumed in order per tool name; an
    exhausted queue repeats its last element. Unlisted tools return ``OK_*``.
    ``settings``: ``{setting_key: value}`` visible to ``get_setting`` in the loop.
    ``real_impl_tools``: tool names whose calls are delegated to the REAL
    ``tool_execution._execute_tool_block_impl`` (use only for calls that a guard rejects
    before anything launches, and only with loopback targets).
    ``tool_executors``: ``{tool: async fn(block) -> result}`` replacing the scripted result for
    that tool (used to run a real guard that rejects before launching anything).
    """
    import src.agent_loop as al
    import src.context_compactor as context_compactor
    import src.tool_execution as tool_execution
    import src.tool_index as tool_index
    from src.agent_runtime.journal import mark_dispatch

    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("TRANSFORMERS_OFFLINE", "1")
    monkeypatch.setattr(tool_index, "get_tool_index", lambda: None)
    values = dict(settings or {})
    monkeypatch.setattr(al, "get_setting", lambda key, default=None: values.get(key, default), raising=False)
    monkeypatch.setattr(al, "get_mcp_manager", lambda: None, raising=False)
    monkeypatch.setattr(tool_execution, "get_mcp_manager", lambda: None)
    monkeypatch.setattr(al, "estimate_tokens", lambda *a, **k: 10, raising=False)
    monkeypatch.setattr(context_compactor, "get_context_length", lambda *a, **k: 128_000)
    # Context-window discovery would query the endpoint's /models URL over HTTP.
    import src.model_context as model_context
    monkeypatch.setattr(model_context, "_query_context_length", lambda *a, **k: (128_000, True))
    monkeypatch.setattr(al, "blocked_tools_for_owner", lambda owner: set(), raising=False)
    # These scenarios test recovery sequencing. As in the existing loop-control
    # suites (tests/test_agent_rounds_exhausted._patch_common) the prompt-integrity
    # gate is not armed by the synthetic tool output, otherwise the second tool
    # call would turn into an approval test. Authority, contract and policy
    # admission in the real dispatcher are NOT bypassed.
    import src.tool_capabilities as tool_capabilities
    monkeypatch.setattr(al, "tool_result_should_arm_gate", lambda *a, **k: False, raising=False)
    monkeypatch.setattr(tool_capabilities, "tool_result_should_arm_gate", lambda *a, **k: False)

    async def _no_direct_provider(*args, **kwargs):
        raise RuntimeError("no direct provider in this harness")
        yield

    monkeypatch.setattr(al, "stream_llm", _no_direct_provider)

    # The forced-final path may attempt a one-shot "grace synthesis" through
    # llm_core.llm_call_async. There is no provider in this harness: it must
    # fail closed without any network access.
    import src.llm_core as llm_core

    async def _no_provider_call(*args, **kwargs):
        raise RuntimeError("no provider call in this harness")

    monkeypatch.setattr(llm_core, "llm_call_async", _no_provider_call)

    queues = {tool: list(items) for tool, items in (results or {}).items()}
    dispatched: list = []

    async def _scripted_impl(block, *args, **kwargs):
        # The production handlers mark the receipt boundary when a call actually
        # reaches execution; the double must do the same, or the effect log would
        # record every call as never dispatched.
        mark_dispatch()
        dispatched.append((block.tool_type, block.content))
        if executor_hook is not None:
            await executor_hook(block, len(dispatched))
        queue = queues.get(block.tool_type)
        if tool_executors and block.tool_type in tool_executors:
            # A real tool implementation reached through the real dispatcher and the
            # coordinator's own dispatch task (for guard-style rejections that never launch).
            return block.tool_type, dict(await tool_executors[block.tool_type](block))
        if queue:
            result = queue.pop(0) if len(queue) > 1 else queue[0]
        elif block.tool_type in ("edit_file", "write_file"):
            result = _apply_to_disposable_file(block)
        elif block.tool_type == "read_file":
            result = OK_READ
        else:
            result = {"output": "ok", "exit_code": 0}
        return block.tool_type, dict(result)

    _real_impl = tool_execution._execute_tool_block_impl

    async def _dispatching_impl(block, *args, **kwargs):
        if block.tool_type in real_impl_tools:
            dispatched.append((block.tool_type, block.content))
            return await _real_impl(block, *args, **kwargs)
        return await _scripted_impl(block, *args, **kwargs)

    monkeypatch.setattr(tool_execution, "_execute_tool_block_impl", _dispatching_impl)

    state = {"n": 0}
    tools_per_round: list = []
    seen_messages: list = []

    async def provider(_candidates, messages, **kwargs):
        index = state["n"]
        state["n"] += 1
        tools_per_round.append(sorted(
            (t.get("function") or t).get("name", "") for t in (kwargs.get("tools") or [])))
        seen_messages.append([dict(m) for m in messages])
        step = rounds[index] if index < len(rounds) else "Final answer."
        if isinstance(step, str):
            yield f'data: {json.dumps({"delta": step})}\n\n'
        else:
            calls = [
                {"id": f"call-{index}-{i}", "name": name, "arguments": json.dumps(args)}
                for i, (name, args) in enumerate(step)
            ]
            yield f'data: {json.dumps({"type": "tool_calls", "calls": calls})}\n\n'
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(al, "stream_llm_with_fallback", provider, raising=False)

    workspace = make_workspace(tmp_path)
    kwargs = dict(
        max_rounds=max_rounds, relevant_tools=set(relevant_tools), workspace=workspace,
        owner="admin", session_id="g07-scenario", tool_policy=tool_policy,
    )
    # A validated execution-enabled ingress is an explicit sealed input, not an inference.
    from tests.helpers.authority_fixtures import trusted_execution_authority
    kwargs["request_authority"] = trusted_execution_authority(
        message, owner="admin", session_id="g07-scenario", workspace=workspace, policy=tool_policy)
    kwargs.update(loop_kwargs)
    gen = al.stream_agent_loop(
        "http://127.0.0.1:9/v1", "gpt-4o", [{"role": "user", "content": message}], **kwargs)
    chunks: list = []
    try:
        async for chunk in gen:
            chunks.append(chunk)
    finally:
        await gen.aclose()
    events = []
    for chunk in chunks:
        assert chunk.endswith("\n\n") and chunk.startswith("data: "), chunk
        if chunk.startswith("data: [DONE]"):
            events.append({"type": "[DONE]"})
        else:
            events.append(json.loads(chunk[6:]))
    _maybe_dump(events, values)
    return ScenarioResult(
        events=events, chunks=chunks, dispatched=dispatched, provider_rounds=state["n"],
        tools_per_round=tools_per_round, user_messages=seen_messages)


_DUMP_COUNTER: dict = {}


def _maybe_dump(events, settings) -> None:
    """With ``G07_SSE_DUMP_DIR`` set, write this run's normalized stream, named by test and
    active experiment flags, so the same suite run on two source trees can be diffed."""
    import os
    from pathlib import Path

    target = os.environ.get("G07_SSE_DUMP_DIR")
    if not target:
        return
    current = os.environ.get("PYTEST_CURRENT_TEST", "unknown").split(" ")[0]
    stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", current.split("::", 1)[-1])
    flags = "+".join(sorted(k for k, v in (settings or {}).items() if k.startswith("hv2_") and v is True)) or "flags-off"
    count = _DUMP_COUNTER.get((stem, flags), 0)
    _DUMP_COUNTER[(stem, flags)] = count + 1
    Path(target).mkdir(parents=True, exist_ok=True)
    (Path(target) / f"{stem}.{count}.{flags}.json").write_text(
        json.dumps(normalize(events), indent=1, sort_keys=True))
