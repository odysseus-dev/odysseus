"""A note with a collaborator can hold somebody else's words, so the gate counts it as outside text.

manage_notes marks the result from the notes it loaded. The mark has to survive
the run, the saved chat, a scheduled task and a compacted history. Notes that
nobody else can open stay the user's own words.
"""
import json

import pytest

from core.database import NoteShare
from core.models import ChatMessage
from routes.chat_routes import _AgentRenderState
from src.agent_runtime.outcome import OutcomeReader
from src.tool_execution import format_tool_result
from src.tools.notes import do_manage_notes
from tests.approval_security_helpers import security_admin  # noqa: F401  (fixture)
from tests.test_canonical_execution_candidate import candidate  # noqa: F401  (fixture)
from tests.test_history_outside_sources import _next_turn, _turn
from tests.test_note_agent_edit_scope import MINE, OTHER, _loop_run, db  # noqa: F401  (fixture)
from tests.test_trust_order_after_trimming import gates  # noqa: F401  (fixture)

MARK = "note_shared"
LIST = ("manage_notes", {"action": "list"})
VIEW_OTHER = ("manage_notes", {"action": "view", "id": OTHER})
VIEW_MINE = ("manage_notes", {"action": "view", "id": MINE})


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


def _share(factory, note_id=OTHER):
    with factory() as session:
        session.add(NoteShare(id="share", note_id=note_id, shared_with="bob", permission="edit"))
        session.commit()


@pytest.mark.parametrize("owner", ["alice", "bob"])
@pytest.mark.parametrize("args", [
    {"action": "list"}, {"action": "view", "id": OTHER}, {"action": "search", "query": "Groceries"},
    {"action": "update", "id": OTHER, "content": "- [ ] tea"}, {"action": "toggle_item", "id": OTHER, "index": 0},
], ids=lambda args: args["action"])
async def test_a_result_with_a_shared_note_is_marked_for_both_sides(db, owner, args):  # noqa: F811
    _share(db)
    await do_manage_notes(json.dumps(VIEW_OTHER[1]), owner=owner)  # an item is ticked only after a read
    result = await do_manage_notes(json.dumps(args), owner=owner)
    assert result["exit_code"] == 0, result
    assert result[MARK] is True
    assert MARK not in format_tool_result("manage_notes", result)  # the model does not see it


async def test_a_deleted_note_is_marked_although_its_grants_are_gone(db):  # noqa: F811
    _share(db)
    result = await do_manage_notes(json.dumps({"action": "delete", "id": OTHER}), owner="alice")
    assert result["exit_code"] == 0 and result[MARK] is True


@pytest.mark.parametrize("args", [
    {"action": "view", "id": MINE}, {"action": "search", "query": "Trip"}, {"action": "add", "title": "New"},
], ids=lambda args: args["action"])
async def test_a_result_with_only_private_notes_is_not_marked(db, args):  # noqa: F811
    _share(db)
    result = await do_manage_notes(json.dumps(args), owner="alice")
    assert result["exit_code"] == 0 and MARK not in result


@pytest.mark.parametrize("shared, rounds, marked", [
    (True, [VIEW_OTHER, LIST], [False, True, True]),
    (True, [LIST], [False, True]),
    (True, [VIEW_MINE], [False, False]),
    (False, [VIEW_OTHER, LIST], [False, False, False]),
])
@pytest.mark.parametrize("native", [True, False], ids=["native", "text"])
def test_images_are_links_after_a_shared_note(monkeypatch, db, native, shared, rounds, marked):  # noqa: F811
    if shared:
        _share(db)
    _, _, events = _loop_run(monkeypatch, db, rounds, native=native)
    steps = [event for event in events if event.get("type") == "agent_step"]
    assert [step.get("images_as_links", False) for step in steps] == marked


def _saved(events):
    metrics = next(event["data"] for event in reversed(events) if event.get("type") == "metrics")
    return ChatMessage("assistant", "Done.", metadata={"tool_events": metrics["tool_events"]})


def _stopped(events):
    state = _AgentRenderState()
    for event in events:
        state.consume(event)
    return ChatMessage("assistant", *state.interrupted({}))


def _scheduled(events):
    reader = OutcomeReader()
    for event in events:
        reader.feed(f"data: {json.dumps(event)}\n\n")
    return ChatMessage("assistant", "Done.", metadata={"context_sources": reader.finish().sources})


@pytest.mark.parametrize("keep", [_saved, _stopped, _scheduled])
@pytest.mark.parametrize("entry, shared", [("main", True), ("wrapped", True), ("main", False)])
async def test_an_address_asks_after_private_notes_in_a_later_turn(
        monkeypatch, security_admin, gates, shared_run, entry, keep, shared):  # noqa: F811
    """A shared note first, then the private ones, then an address that the text could have chosen."""
    history = [*_turn(keep(shared_run[shared])), *_turn(_saved(shared_run[False]))]
    gate, _ = await _next_turn(monkeypatch, security_admin, gates, history, entry)
    assert gate.decision_for("youtube_tool").allowed is not shared
    assert gate.images_as_links is shared
    assert gate.decision_for("manage_notes", json.dumps(LIST[1])).allowed


@pytest.fixture
def shared_run(monkeypatch, db):  # noqa: F811
    """The events of a run that lists the notes, before and after one is shared."""
    runs = {}
    for shared in (False, True):
        if shared:
            _share(db)
        with monkeypatch.context() as patch:
            _, _, runs[shared] = _loop_run(patch, db, [LIST], native=True)
    return runs


@pytest.mark.parametrize("source, named", [
    ("tool result: shared notes", "tool result: shared notes"),
    ("tool result: anything else", "tool result: manage_notes"),
])
def test_a_compact_trace_keeps_only_this_name(source, named):
    from backend.agent.compact_history import replayed_history_gate_messages
    from src.tool_history import _compact_trace_gate_sources

    trace = [
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "manage_notes", "arguments": '{"action": "list"}'}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "x",
         "metadata": {"trusted": False, "source": source, "tool_gate_untrusted": True}},
    ]
    assert [m["metadata"]["source"] for m in replayed_history_gate_messages(trace)] == [named]
    assert _compact_trace_gate_sources({"role": "assistant", "metadata": {"clean_v3_turn": trace}}) == [named]


@pytest.mark.parametrize("shared", [True, False])
def test_every_form_of_the_history_keeps_the_name(shared_run, shared):
    from backend.agent.tool_history import append_tool_results
    from src.tool_history import flatten_tool_history, project_tool_history

    name = "shared notes" if shared else "manage_notes"
    result = {"results": "x", "exit_code": 0, **({MARK: True} if shared else {})}
    live = []
    append_tool_results(live, "", [{"id": "c1", "name": "manage_notes", "arguments": "{}"}], [result], ["x"], True, 1)
    assert live[-1]["metadata"]["source"] == f"tool result: {name}"

    saved = _saved(shared_run[shared])
    stored = project_tool_history([{"role": "user", "content": "q"},
                                   {"role": "assistant", "content": saved.content, "metadata": saved.metadata}])
    for messages in (stored, flatten_tool_history(stored)):
        assert name in str([message.get("metadata") for message in messages])
        assert shared is ("shared notes" in str(messages))
