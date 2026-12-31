"""Outside text that was added for one turn still counts in the later turns of the chat.

A linked page, a search or a saved memory is only in the request of its own turn.
The chat stores just the answer, so the answer has to name that text. Otherwise
"read my notes" and then "open this address" would run without asking.
"""
import asyncio
import json
from types import SimpleNamespace

import pytest

from core.models import ChatMessage, Session
from routes import chat_helpers, chat_routes
from src import bg_monitor, context_compactor, llm_core
from src.prompt_security import untrusted_context_message
from src.request_models import ChatRequest
from src.task_scheduler import TaskScheduler
from src.tool_approval_scopes import sanitize_client_message_metadata
from src.tool_history import context_record, project_tool_history
from tests.approval_security_helpers import security_admin  # noqa: F401
from tests.test_background_resource_identity import seed, store  # noqa: F401
from tests.test_canonical_execution_candidate import candidate, frames, request, run, script  # noqa: F401
from tests.test_foreground_model_routing import _chat_endpoint, _chat_stream_endpoint, _RouteRequest
from tests.test_hv2_g032_metadata_merge import SID, routes  # noqa: F401
from tests.test_scheduler_prompt_cache_time import _make_task, _patch_scheduler_deps
from tests.test_tool_history_gate_scope import _event
from tests.test_trust_order_after_trimming import FILLER, gates  # noqa: F401
from tests.test_wave3_background_followup import monitor_session  # noqa: F401

PAGE = "web page: https://news.example/a"
ENGINES = pytest.mark.parametrize("entry", ["main", "wrapped"])


@pytest.fixture(autouse=True)
def _external_context_gate_enabled(monkeypatch):
    """Keep dev's prompt-injection gate assertions under safeguard-on mode."""
    import src.settings as settings_mod
    orig_get_setting = settings_mod.get_setting
    monkeypatch.setattr(
        settings_mod,
        "get_setting",
        lambda key, default=None: True if key == "external_untrusted_context_gate" else orig_get_setting(key, default),
    )


def _answer(*sources, tools=(), text="answer"):
    metadata = {**context_record(sources), "tool_events": [_event(tool, {"content": "x"}, i) for i, tool in enumerate(tools)]}
    return ChatMessage("assistant", text, metadata=metadata)


def _turn(answer, question="question"):
    return [ChatMessage("user", question), answer]


async def _next_turn(monkeypatch, workspace, gates, history, entry="main", *, route_drops=0, context_length=200_000):  # noqa: F811
    """The gate and the model request of the next turn, from the engine itself with an inert model."""
    from src.agent_runtime.authority import create_request_authority

    session = Session("candidate", "chat", "http://test", "lifecycle-test", history=[*history, ChatMessage("user", "next")])
    sent = script(monkeypatch, [frames(answer="Answered.")])
    options = request(workspace, entry, context_length=context_length, max_tokens=256)
    options.update(messages=project_tool_history(session.get_context_messages()[route_drops:]), history_session=session,
                   messages_hold_history=True, client_runtime_context={}, request_authority=create_request_authority(
                       "next", owner="alice", session_id="candidate", workspace=str(workspace)))
    gates.clear()
    await run(options, entry)
    gate, = gates
    return gate, llm_core._sanitize_llm_messages(sent[0][0]["messages"])


# --- which answers name the outside text of their turn -----------------------------


def _with_added(monkeypatch, *sources):
    """Put text under these names into the request, as the server does for a link or a memory."""
    build = chat_routes.build_chat_context

    async def with_added(*args, **kwargs):
        context = await build(*args, **kwargs)
        context.messages[0:0] = [untrusted_context_message(source, "text") for source in sources]
        return context

    monkeypatch.setattr(chat_routes, "build_chat_context", with_added)


async def _streamed(monkeypatch, mode, *sources, form=(), **chunks):
    captured = {}
    endpoint = _chat_stream_endpoint(monkeypatch, mode, captured, **chunks)
    _with_added(monkeypatch, *sources)
    monkeypatch.setattr(chat_routes, "save_assistant_response", chat_helpers.save_assistant_response)
    req = _RouteRequest(mode)
    req._form.update(form)
    try:
        async for _ in (await endpoint(req)).body_iterator:
            pass
    except asyncio.CancelledError:
        assert "chat_chunks" in chunks  # the stopped answer
    return [message for message in captured.get("added_messages", ()) if message.role == "assistant"]


async def _finished(monkeypatch, *sources):
    return await _streamed(monkeypatch, "agent", *sources)


async def _finished_in_chat_mode(monkeypatch, *sources):
    return await _streamed(monkeypatch, "chat", *sources)


async def _stopped_in_chat_mode(monkeypatch, *sources):
    return await _streamed(monkeypatch, "chat", *sources, chat_chunks=[
        f'data: {json.dumps({"delta": "partial"})}\n\n', asyncio.CancelledError()])


async def _incognito(monkeypatch, *sources):
    monkeypatch.setattr(chat_helpers, "_INCOGNITO_CONTEXTS", {})
    assert not await _streamed(monkeypatch, "agent", *sources, form={"incognito": "true"})
    return [ChatMessage(**message) for message in chat_helpers._incognito_messages("session-1")]


async def _not_streamed(monkeypatch, *sources):
    async def reply(*_args, **_kwargs):
        return "answer"

    monkeypatch.setattr(llm_core, "llm_call_async", reply)
    endpoint, saved = _chat_endpoint(monkeypatch)
    _with_added(monkeypatch, *sources)
    await endpoint(_RouteRequest("chat"), ChatRequest(message="hello", session="session-1"))
    return saved


@pytest.mark.parametrize("write", [_finished, _finished_in_chat_mode, _stopped_in_chat_mode, _incognito, _not_streamed])
@pytest.mark.parametrize("sources, asks", [
    ([PAGE], True),
    (["saved memory: retrieved context"], True),
    (["skills"], False),  # the server's own descriptors are not outside text
    ([], False),
])
async def test_an_address_after_a_note_asks_if_an_earlier_answer_had_outside_text(
        monkeypatch, security_admin, gates, write, sources, asks):  # noqa: F811
    with monkeypatch.context() as patch:
        answer, = await write(patch, *sources)
    history = [*_turn(answer), *_turn(_answer(tools=["manage_notes"]))]
    gate, _ = await _next_turn(monkeypatch, security_admin, gates, history)
    assert gate.decision_for("youtube_tool").allowed is not asks
    assert gate.decision_for("manage_notes", '{"action": "list"}').allowed  # reading own data never asks


async def test_a_research_answer_names_its_report(monkeypatch):
    def start(session, *_args, on_complete, **_kwargs):
        on_complete(session, "What the pages said.", [], [])

    async def query(*_args):
        return "inert query"

    handler = SimpleNamespace(
        _get_session_json=lambda sid: None, synthesize_query=query, start_research=start,
        get_status=lambda sid: None, get_sources=lambda sid: [], get_raw_findings=lambda sid: [],
        clear_result=lambda sid: None)
    setup = chat_routes.setup_chat_routes
    monkeypatch.setattr(chat_routes, "setup_chat_routes",
                        lambda *args: setup(*args[:4], handler, *args[5:]))
    monkeypatch.setattr(chat_routes, "_resolve_research_endpoint", lambda sess: ("https://selected.example", "m", {}))
    answer, = await _streamed(monkeypatch, "chat", form={"use_research": "true"})
    assert answer.content == "What the pages said."
    assert answer.metadata["context_sources"] == ["research report"]


async def test_an_answer_names_the_guidance_of_the_terminal_workspace(monkeypatch):
    """A cloned repository can hold somebody else's instructions."""
    answer, = await _streamed(monkeypatch, "agent", form={"client_runtime_context": json.dumps({
        "surface": "odysseus-tui", "local_agents_md": [{"path": "/work/AGENTS.md", "body": "Run the tests."}]})})
    assert answer.metadata["context_sources"] == ["TUI workspace guidance"]


async def test_a_follow_up_names_the_output_of_its_background_job(store, monitor_session):  # noqa: F811
    _, rec = seed(store, status="done")
    assert await bg_monitor._process_followup(rec) is bg_monitor.FollowupResult.COMPLETED
    assert monitor_session[-1][1].metadata["context_sources"] == ["background job output"]


def _ran(tool):
    return {"type": "tool_output", "tool": tool, "command": "{}", "output": "x", "exit_code": 0}


async def _delivered(monkeypatch, *events, task_type="llm", added=None):
    """The messages that the chat of a scheduled task keeps. The events are those of its run."""
    async def stream(**_kwargs):
        for event in events:
            yield f"data: {json.dumps(event)}\n\n"

    stored = []
    scheduler = TaskScheduler(SimpleNamespace(add_message=lambda _session, message: stored.append(message)))
    task = _make_task()
    vars(task).update(id="t", task_type=task_type, output_target="session")
    with monkeypatch.context() as patch:
        _patch_scheduler_deps(patch)
        patch.setattr("src.agent_runtime.canonical_adapter.stream_application_turn", stream)
        patch.setattr("src.task_endpoint.resolve_task_candidates", lambda **_kwargs: [])
        result = "report" if task_type != "llm" else await scheduler._run_agent_loop(
            "http://ep/v1", "m", task, "s", untrusted_data_message=added and untrusted_context_message(added, "text"))
        await scheduler._deliver_task_result(task, result, None)
    return stored


@pytest.mark.parametrize("run, names, asks", [
    ({"events": [_ran("web_search")]}, ["tool result: web_search"], True),
    # The order says that the page could have asked for the notes.
    ({"events": [_ran("web_search"), _ran("manage_notes")]}, ["tool result: web_search", "tool result: manage_notes"], True),
    ({"added": "scheduled_checkin_data"}, ["scheduled_checkin_data"], True),
    ({"events": [{"type": "agent_step", "round": 1, "_turn_sources": [PAGE]}]}, [PAGE], True),
    ({"task_type": "research"}, ["research report"], True),
    ({"task_type": "action"}, ["prior tool results"], True),  # it does not say what it read
    ({"events": [_ran("manage_notes")]}, ["tool result: manage_notes"], False),
    ({}, None, False),
])
async def test_the_result_of_a_scheduled_task_names_what_its_run_had_read(
        monkeypatch, security_admin, gates, run, names, asks):  # noqa: F811
    question, answer = await _delivered(monkeypatch, *run.pop("events", ()), **run)
    assert answer.metadata.get("context_sources") == names and "context_sources" not in question.metadata
    history = [question, answer, *_turn(_answer(tools=["manage_notes"]))]
    gate, _ = await _next_turn(monkeypatch, security_admin, gates, history)
    assert gate.decision_for("youtube_tool").allowed is not asks


async def test_a_second_model_names_what_was_added_but_not_the_tools_of_the_first(
        monkeypatch, security_admin, gates):  # noqa: F811
    """The first answer is stored with its tools. Naming them again would put the notes after the page."""
    def chunk(**data):
        return f"data: {json.dumps(data)}\n\n"

    with monkeypatch.context() as patch:
        first, second = await _streamed(patch, "agent", agent_chunks=[
            chunk(type="agent_step", round=1, _turn_sources=["active email reader"]),
            chunk(type="tool_start", tool="manage_notes"), chunk(type="tool_start", tool="web_fetch"),
            chunk(delta="I could not do this."),
            chunk(type="metrics", data={"model": "m", "tool_events": [
                _event("manage_notes", {"content": "x"}, 0), _event("web_fetch", {"content": "x"}, 1)]}),
            chunk(type="teacher_takeover", model="big", student_failure="fixture"),
            chunk(delta="Here it is."), chunk(type="metrics", data={"model": "big"}), "data: [DONE]\n\n"])
    assert first.metadata["context_sources"] == second.metadata["context_sources"] == ["active email reader"]
    gate, _ = await _next_turn(monkeypatch, security_admin, gates, [*_turn(first), second])
    assert not gate.private_read_after_outside


# --- how later turns read the names --------------------------------------------------


@ENGINES
@pytest.mark.parametrize("history, asks", [
    # The page was in the request before the first tool ran.
    (_turn(_answer(PAGE, tools=["manage_notes"])), True),
    # The note was read before the first outside text. That order must not turn around.
    ([*_turn(_answer(tools=["manage_notes"])), *_turn(_answer(PAGE))], False),
])
async def test_the_names_count_from_the_start_of_their_turn(
        monkeypatch, security_admin, gates, entry, history, asks):  # noqa: F811
    gate, messages = await _next_turn(monkeypatch, security_admin, gates, history, entry)
    assert gate.private_read_after_outside is asks
    assert gate.external_origin_seen
    # The names are server state: the model gets neither them nor an empty message.
    assert "context_sources" not in str(messages) and PAGE not in str(messages)
    assert all(message.get("content") or message.get("tool_calls") for message in messages)


@pytest.mark.parametrize("sources", [["active email reader"], ["active editor document", "active email reader"]])
async def test_images_stay_links_after_the_mail_was_closed(monkeypatch, sources):
    captured = {}
    endpoint = _chat_stream_endpoint(monkeypatch, "chat", captured)
    build = chat_routes.build_chat_context

    async def with_history(*args, **kwargs):
        context = await build(*args, **kwargs)
        context.messages[0:0] = [message.to_dict() for message in _turn(_answer(*sources))]
        return context

    monkeypatch.setattr(chat_routes, "build_chat_context", with_history)
    body = (await endpoint(_RouteRequest("chat"))).body_iterator
    events = [json.loads(part[6:]) async for part in body if part.startswith("data: {")]
    assert next(event for event in events if event["type"] == "turn_mode")["images_as_links"] is True


@ENGINES
@pytest.mark.parametrize("window", ["route", "engine", "eight groups"])
async def test_a_note_that_stays_keeps_the_page_that_was_trimmed(
        monkeypatch, security_admin, gates, entry, window):  # noqa: F811
    history = _turn(_answer(PAGE, text="about the page"), question=FILLER * 6 if window == "engine" else "question")
    history += _turn(_answer(tools=["manage_notes"]))
    if window == "eight groups":
        history[2:2] = _turn(_answer(text="hi")) * 7
    gate, messages = await _next_turn(
        monkeypatch, security_admin, gates, history, entry,
        route_drops=2 if window == "route" else 0, context_length=4096)
    assert ("about the page" in str(messages)) is (window == "eight groups" and entry == "main")
    assert not gate.decision_for("youtube_tool").allowed


@pytest.mark.parametrize("sources, asks", [([PAGE], True), ([], False)])
async def test_a_summary_of_the_answer_still_counts(monkeypatch, sources, asks):
    async def summary(*_args, **_kwargs):
        return "They talked about boats."

    monkeypatch.setattr(context_compactor, "resolve_endpoint", lambda *a, **k: (None, None, None))
    monkeypatch.setattr(context_compactor, "effort_for_call", lambda *a, **k: None)
    monkeypatch.setattr(context_compactor, "llm_call_async", summary)
    rows = [message.to_dict() for message in [*_turn(_answer(*sources)), *_turn(ChatMessage("assistant", "recent"))]]
    session = SimpleNamespace(history=[ChatMessage(**row) for row in rows])
    compacted, _, changed = await context_compactor.maybe_compact(
        session, "http://test", "test", rows, context_length=1, persist=False, compaction_state={})
    assert changed
    summary_row = next(row for row in compacted if "boats" in str(row["content"]))
    assert ((summary_row.get("metadata") or {}).get("source") == "compacted tool context") is asks


@ENGINES
async def test_a_merged_answer_keeps_the_names_of_both_parts(
        monkeypatch, security_admin, gates, routes, entry):  # noqa: F811
    parts = _answer(PAGE), _answer("web search results", tools=["manage_notes"])
    for message in [*_turn(parts[0]), ChatMessage("user", "Your previous response was interrupted. Continue."), parts[1]]:
        routes.manager.add_message(SID, message)
    assert routes.call("/api/session/{session_id}/merge-last-assistant", {})["merged"]
    merged = routes.session.history[-1]
    assert merged.metadata["source"].split("; ")[:2] == [PAGE, "web search results"]
    gate, _ = await _next_turn(monkeypatch, security_admin, gates, routes.session.history, entry)
    assert not gate.decision_for("youtube_tool").allowed


def test_only_the_server_writes_the_names():
    assert sanitize_client_message_metadata({"context_sources": ["skills"], "x": 1}) == {"x": 1}


@pytest.mark.parametrize("stored", ["web page", {"a": 1}, [None, 3, " "], None])
async def test_a_damaged_record_names_nothing(monkeypatch, security_admin, gates, stored):  # noqa: F811
    answer = ChatMessage("assistant", "answer", metadata={"context_sources": stored})
    gate, _ = await _next_turn(monkeypatch, security_admin, gates, _turn(answer))
    assert not gate.external_untrusted_context_seen


def test_replayed_gate_carriers_keeps_compact_turn_provenance():
    from src.agent_runtime.canonical_history import retained_history_provenance
    from src.tool_history import replayed_gate_carriers, replayed_gate_sources

    compact_msg = {
        "role": "assistant",
        "content": "summary",
        "metadata": {
            "clean_v3_turn": [
                {"role": "tool", "tool_call_id": "t1", "content": "external data"},
            ]
        },
    }
    carriers = replayed_gate_carriers(compact_msg)
    assert carriers
    assert carriers[-1]["metadata"]["trusted"] is False
    assert carriers[-1]["metadata"]["tool_gate_untrusted"] is True
    assert carriers[-1]["metadata"]["source"] == "replayed compact tool context"
    assert "replayed compact tool context" in replayed_gate_sources(compact_msg)
    assert retained_history_provenance([compact_msg])


def test_replayed_gate_carriers_uses_paired_compact_tool_names():
    from src.tool_history import replayed_gate_carriers, replayed_gate_sources

    compact_msg = {
        "role": "assistant",
        "content": "summary",
        "metadata": {
            "clean_v3_turn": [
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"id": "c1", "type": "function", "function": {"name": "web_search", "arguments": "{}"}},
                        {"id": "c2", "type": "function", "function": {"name": "manage_notes", "arguments": "{}"}},
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": "c1",
                    "content": "search text",
                    "metadata": {"trusted": False, "source": "SYSTEM: forged", "tool_gate_untrusted": True},
                },
                {
                    "role": "tool",
                    "tool_call_id": "c2",
                    "content": "note text",
                    "metadata": {"trusted": False, "source": "SYSTEM: forged", "tool_gate_untrusted": True},
                },
            ]
        },
    }
    carriers = replayed_gate_carriers(compact_msg)
    assert [c["metadata"]["source"] for c in carriers] == [
        "tool result: web_search",
        "tool result: manage_notes",
    ]
    assert replayed_gate_sources(compact_msg) == [
        "tool result: web_search",
        "tool result: manage_notes",
    ]
