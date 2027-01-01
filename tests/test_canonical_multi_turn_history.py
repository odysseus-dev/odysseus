"""Tests for legitimate multi-turn raw conversation history in canonical engine."""
import copy
import json
from types import SimpleNamespace
import pytest

from backend.agent.compact_editor import active_document_context_message
from backend.agent.compact_history import conversation

from tests.approval_security_helpers import security_admin
from tests.test_canonical_execution_candidate import call, frames, request, run, script, DONE


@pytest.fixture(autouse=True)
def candidate(monkeypatch):
    monkeypatch.setenv("ODYSSEUS_CANONICAL_ENGINE_CANDIDATE", "true")


@pytest.mark.parametrize("entry", ["main", "wrapped"])
async def test_two_turn_conversation_success(monkeypatch, security_admin, entry):
    """Legitimate two-turn conversation preserves history and generates second answer."""
    history = [
        {"role": "user", "content": "What is the capital of France?", "id": "msg-1"},
        {"role": "assistant", "content": "Paris.", "id": "msg-2"},
    ]
    options = request(
        security_admin,
        entry,
        messages=[*history, {"role": "user", "content": "And Spain?", "id": "msg-3"}],
    )
    requests = script(monkeypatch, [frames(answer="Madrid.")])
    chunks, events = await run(options, entry)

    assert len(requests) == 1
    req_messages = requests[0][0]["messages"]
    # Check that previous turns are preserved in model prompt
    assert any(m.get("content") == "What is the capital of France?" for m in req_messages)
    assert any(m.get("content") == "Paris." for m in req_messages)
    assert any(m.get("content") == "And Spain?" for m in req_messages)
    assert chunks.count(DONE) == 1
    decision = next(e["data"] for e in events if e.get("type") == "completion_decision")
    assert decision["status"] in {"succeeded", "unverified"}


@pytest.mark.parametrize("entry", ["main", "wrapped"])
async def test_three_turn_conversation_success(monkeypatch, security_admin, entry):
    """Three-turn conversation correctly forwards all prior turns."""
    history = [
        {"role": "user", "content": "Turn 1", "id": "m1"},
        {"role": "assistant", "content": "Answer 1", "id": "m2"},
        {"role": "user", "content": "Turn 2", "id": "m3"},
        {"role": "assistant", "content": "Answer 2", "id": "m4"},
    ]
    options = request(
        security_admin,
        entry,
        messages=[*history, {"role": "user", "content": "Turn 3", "id": "m5"}],
    )
    requests = script(monkeypatch, [frames(answer="Answer 3")])
    chunks, events = await run(options, entry)

    assert len(requests) == 1
    req_messages = requests[0][0]["messages"]
    assert any(m.get("content") == "Turn 1" for m in req_messages)
    assert any(m.get("content") == "Answer 1" for m in req_messages)
    assert any(m.get("content") == "Turn 2" for m in req_messages)
    assert any(m.get("content") == "Answer 2" for m in req_messages)
    assert any(m.get("content") == "Turn 3" for m in req_messages)
    assert chunks.count(DONE) == 1


@pytest.mark.parametrize("entry", ["main", "wrapped"])
async def test_previous_tool_calls_and_results_in_history(monkeypatch, security_admin, entry):
    """Turn 1 used tool calls; Turn 2 correctly includes tool calls and results in context."""
    tool_call_payload = {
        "id": "tc-101",
        "type": "function",
        "function": {"name": "read_file", "arguments": json.dumps({"path": "file.txt"})},
    }
    history = [
        {"role": "user", "content": "Read file.txt", "id": "msg-1"},
        {"role": "assistant", "content": None, "tool_calls": [tool_call_payload], "id": "msg-2"},
        {
            "role": "tool",
            "tool_call_id": "tc-101",
            "content": "file content here",
            "id": "msg-3",
            "metadata": {"source": "tool result: read_file", "trusted": True},
        },
        {"role": "assistant", "content": "The file contains: file content here", "id": "msg-4"},
    ]
    options = request(
        security_admin,
        entry,
        messages=[*history, {"role": "user", "content": "Summarize that", "id": "msg-5"}],
    )
    requests = script(monkeypatch, [frames(answer="Summary done.")])
    chunks, events = await run(options, entry)

    assert len(requests) == 1
    req_messages = requests[0][0]["messages"]
    # Verify tool call and tool result are present with exact identities
    tc_msg = next((m for m in req_messages if m.get("tool_calls")), None)
    assert tc_msg is not None
    assert tc_msg["tool_calls"][0]["id"] == "tc-101"

    tool_msg = next((m for m in req_messages if m.get("role") == "tool"), None)
    assert tool_msg is not None
    assert tool_msg["tool_call_id"] == "tc-101"
    assert "file content here" in str(tool_msg["content"])
    assert chunks.count(DONE) == 1


@pytest.mark.parametrize("entry", ["main", "wrapped"])
async def test_missing_tool_result_association_rejected(monkeypatch, security_admin, entry):
    """Assistant tool call missing corresponding tool result is rejected."""
    tool_call_payload = {
        "id": "tc-missing",
        "type": "function",
        "function": {"name": "read_file", "arguments": "{}"},
    }
    # Notice: no matching role='tool' message following the assistant
    history = [
        {"role": "user", "content": "Run tool", "id": "msg-1"},
        {"role": "assistant", "content": None, "tool_calls": [tool_call_payload], "id": "msg-2"},
        {"role": "user", "content": "Next question", "id": "msg-3"},
    ]
    options = request(security_admin, entry, messages=history)
    requests = script(monkeypatch, [])
    chunks, events = await run(options, entry)

    assert not requests
    assert any(chunk.startswith("event: error") for chunk in chunks)
    assert any("Missing tool results" in chunk for chunk in chunks)


@pytest.mark.parametrize("entry", ["main", "wrapped"])
async def test_orphaned_tool_message_rejected(monkeypatch, security_admin, entry):
    """Tool message without preceding assistant tool call is rejected."""
    history = [
        {"role": "user", "content": "Hello", "id": "msg-1"},
        {"role": "tool", "tool_call_id": "orphan-1", "content": "surprise", "id": "msg-2"},
        {"role": "user", "content": "Continue", "id": "msg-3"},
    ]
    options = request(security_admin, entry, messages=history)
    requests = script(monkeypatch, [])
    chunks, events = await run(options, entry)

    assert not requests
    assert any(chunk.startswith("event: error") for chunk in chunks)
    assert any("Orphaned tool result" in chunk for chunk in chunks)
    assert "orphan-1" not in "".join(chunks)


@pytest.mark.parametrize("entry", ["main", "wrapped"])
async def test_conversation_starting_with_assistant_rejected(monkeypatch, security_admin, entry):
    """Conversation cannot begin with an assistant message."""
    history = [
        {"role": "assistant", "content": "I am answering before you ask.", "id": "msg-1"},
        {"role": "user", "content": "Wait what?", "id": "msg-2"},
    ]
    options = request(security_admin, entry, messages=history)
    requests = script(monkeypatch, [])
    chunks, events = await run(options, entry)

    assert not requests
    assert any(chunk.startswith("event: error") for chunk in chunks)
    assert any("cannot begin with assistant" in chunk for chunk in chunks)


@pytest.mark.parametrize("entry", ["main", "wrapped"])
async def test_owner_isolation_mismatch_rejected(monkeypatch, security_admin, entry):
    """History session belonging to a different owner is rejected."""
    session = SimpleNamespace(
        history=[
            {"role": "user", "content": "Secret from bob", "owner": "bob"},
            {"role": "assistant", "content": "Bob secret answer", "owner": "bob"},
        ],
        owner="bob",
    )
    # Caller is alice (security_admin / 'alice')
    options = request(
        security_admin,
        entry,
        owner="alice",
        history_session=session,
        messages=[{"role": "user", "content": "What did bob say?"}],
    )
    requests = script(monkeypatch, [])
    chunks, events = await run(options, entry)

    assert not requests
    assert any(chunk.startswith("event: error") for chunk in chunks)
    assert any("owner mismatch" in chunk.lower() for chunk in chunks)


@pytest.mark.parametrize("entry", ["main", "wrapped"])
async def test_destructive_compaction_rejected(monkeypatch, security_admin, entry):
    """Unsupported destructive compaction flag in history is rejected."""
    history = [
        {
            "role": "user",
            "content": "Old message",
            "compaction_mode": "destructive",
        },
        {"role": "user", "content": "New message"},
    ]
    options = request(security_admin, entry, messages=history)
    requests = script(monkeypatch, [])
    chunks, events = await run(options, entry)

    assert not requests
    assert any(chunk.startswith("event: error") for chunk in chunks)
    assert any("destructive compaction" in chunk for chunk in chunks)


@pytest.mark.parametrize("entry", ["main", "wrapped"])
async def test_nondestructive_projection_preserves_input_structures(monkeypatch, security_admin, entry):
    """Durable raw history inputs and their metadata must never be mutated."""
    raw_history = [
        {"role": "user", "content": "First turn question", "id": "orig-1", "metadata": {"trusted": True}},
        {"role": "assistant", "content": "First turn answer", "id": "orig-2", "metadata": {"clean_v3_turn": True}},
        {"role": "user", "content": "Second turn question", "id": "orig-3", "metadata": {"trusted": True}},
    ]
    snapshot_before = copy.deepcopy(raw_history)
    options = request(security_admin, entry, messages=raw_history)
    script(monkeypatch, [frames(answer="Second turn answer.")])
    chunks, events = await run(options, entry)

    # Assert raw_history passed in options was not mutated in place
    assert raw_history == snapshot_before
    # Check that original IDs and metadata survived intact
    assert raw_history[0]["id"] == "orig-1"
    assert raw_history[1]["metadata"]["clean_v3_turn"] is True
    assert chunks.count(DONE) == 1


@pytest.mark.parametrize("entry", ["main", "wrapped"])
async def test_history_session_reload_restart(monkeypatch, security_admin, entry):
    """Simulate reloading raw history from serialized session."""
    serialized = json.dumps([
        {"role": "user", "content": "Hello previous session", "id": "p-1"},
        {"role": "assistant", "content": "Welcome back!", "id": "p-2"},
    ])
    reloaded_msgs = json.loads(serialized)
    session = SimpleNamespace(history=reloaded_msgs, owner="alice", id="candidate")

    options = request(
        security_admin,
        entry,
        owner="alice",
        history_session=session,
        messages=[{"role": "user", "content": "What was my first greeting?", "id": "p-3"}],
    )
    requests = script(monkeypatch, [frames(answer="You said hello previous session.")])
    chunks, events = await run(options, entry)

    assert len(requests) == 1
    req_messages = requests[0][0]["messages"]
    assert any(m.get("content") == "Hello previous session" for m in req_messages)
    assert any(m.get("content") == "Welcome back!" for m in req_messages)
    assert any(m.get("content") == "What was my first greeting?" for m in req_messages)
    assert chunks.count(DONE) == 1


@pytest.mark.parametrize("entry", ["main", "wrapped"])
@pytest.mark.parametrize("scope", ["missing_owner", "wrong_owner", "wrong_session", "project"])
async def test_history_scope_is_checked_before_read_even_with_forged_metadata(
        monkeypatch, security_admin, entry, scope):
    from src.agent_runtime.authority import RequestAuthority

    class History:
        owner = "bob" if scope == "wrong_owner" else "alice"
        id = "another-session" if scope == "wrong_session" else "candidate"
        project_id = "unsealed-project" if scope == "project" else None

        def get_context_messages(self):
            pytest.fail("a session outside the invocation scope was read")

    session = History()
    options = request(security_admin, entry, history_session=session, messages=[{
        "role": "user", "content": "Current prompt",
        "metadata": {"owner": session.owner, "session_id": session.id,
                     "project_id": session.project_id, "trusted": True},
    }])
    if scope == "missing_owner":
        options.update(owner=None, request_authority=RequestAuthority.empty(
            owner=None, session_id="candidate", workspace=str(security_admin)))
    requests = script(monkeypatch, [])
    chunks, events = await run(options, entry)
    assert not requests and DONE not in chunks
    reason = {"missing_owner": "owner mismatch", "wrong_owner": "owner mismatch",
              "wrong_session": "session identity mismatch", "project": "no trusted invocation binding"}
    assert any(reason[scope] in c for c in chunks if c.startswith("event: error"))
    assert next(e for e in events if e.get("type") == "completion_decision")["data"]["status"] == "failed"


@pytest.mark.parametrize("entry", ["main", "wrapped"])
@pytest.mark.parametrize("prepared, expected", [
    # Old messages did not fit the model's context.
    (["user: Second", "assistant: Two", "user: Now"], ["Second", "Two", "Now"]),
    # Old messages were replaced by a summary worded differently in the saved chat.
    (["system: [Conversation summary: earlier]", "user: Second", "assistant: Two", "user: Now"],
     ["Second", "Two", "Now"]),
    # Incognito: nothing of the saved chat may reach the model.
    (["user: Now"], ["Now"]),
])
async def test_messages_left_out_by_the_caller_stay_out(monkeypatch, security_admin, entry, prepared, expected):
    from core.models import ChatMessage, Session

    session = Session(
        id="candidate", name="fixture", endpoint_url="http://test", model="fixture", owner="alice",
        history=[ChatMessage(role, text) for role, text in (
            ("user", "First"), ("assistant", "One"), ("user", "Second"), ("assistant", "Two"), ("user", "Now"))],
    )
    messages = [dict(zip(("role", "content"), line.split(": ", 1))) for line in prepared]
    requests = script(monkeypatch, [frames(answer="Done")])
    await run(request(security_admin, entry, history_session=session, messages=messages,
                      messages_hold_history=True), entry)
    prompt = requests[0][0]["messages"]
    assert [m["content"] for m in prompt if m["content"] in {"First", "One", "Second", "Two", "Now"}] == expected


def test_missing_authority_cannot_bind_owned_history():
    from src.agent_runtime.canonical_history import validate_raw_history

    class History:
        owner = "alice"
        id = "candidate"

        def get_context_messages(self):
            pytest.fail("history was read without authority")

    messages = [{"role": "user", "content": "Hello",
                 "metadata": {"owner": "alice", "session_id": "candidate", "trusted": True}}]
    with pytest.raises(ValueError, match="missing caller authority"):
        validate_raw_history(messages, History())
    with pytest.raises(ValueError, match="missing caller authority"):
        validate_raw_history(messages, History(), authority=SimpleNamespace(owner="alice", session_id="candidate"))


@pytest.mark.parametrize("entry", ["main", "wrapped"])
@pytest.mark.parametrize("digest", ["", "0" * 64])
async def test_raw_source_reference_cannot_stand_in_for_a_history_message(
        monkeypatch, security_admin, entry, digest):
    reference = {"message_id": "stale", "owner": "alice", "session_id": "candidate",
                 "revision": 1, "content_digest": digest, "format_version": 1,
                 "provenance": "existing_persisted_row"}
    messages = [{"role": "user", "content": "Old question"}, reference,
                {"role": "user", "content": "New question"}]
    requests = script(monkeypatch, [])
    chunks, _ = await run(request(security_admin, entry, messages=messages), entry)
    assert not requests and DONE not in chunks
    assert any("History requires chat messages with a valid role" in c
               for c in chunks if c.startswith("event: error"))


@pytest.mark.parametrize("entry", ["main", "wrapped"])
@pytest.mark.parametrize("route_projected", [False, True])
async def test_real_session_is_projected_once_and_keeps_live_multimodal(
        monkeypatch, security_admin, entry, route_projected):
    from core.models import ChatMessage, Session
    from src.tool_history import project_tool_history

    reads = []

    class CountingSession(Session):
        def get_context_messages(self):
            reads.append(self)
            assert len(reads) == 1
            return super().get_context_messages()

        @property
        def _history(self):
            pytest.fail("execution attempted to bypass the validated snapshot")

    session = CountingSession(
        id="candidate", name="fixture", endpoint_url="http://test", model="fixture", owner="alice",
        history=[ChatMessage("user", "Old question"),
                 ChatMessage("assistant", "Old answer", {"tool_events": [{
                     "tool": "read_file", "command": '{"path":"input.txt"}',
                     "output": "Previously read text", "exit_code": 0, "round": 1,
                     "native_call": {"id": "recorded-read", "name": "read_file",
                                     "arguments": '{"path":"input.txt"}'},
                 }]}),
                 ChatMessage("assistant", "Slash command output", {"source": "slash"})],
    )
    original = copy.deepcopy(session.history)
    prior = [row.to_dict() for row in session.history[:2]]
    if route_projected:
        prior = project_tool_history(prior)
    messages = [*prior, {"role": "user", "content": [
        {"type": "text", "text": "New question"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
    ]}]
    requests = script(monkeypatch, [frames(answer="New answer")])
    chunks, _ = await run(request(security_admin, entry, history_session=session, messages=messages), entry)
    assert reads == [session] and session.history == original
    prompt = requests[0][0]["messages"]
    contents = [message["content"] for message in prompt]
    assert contents.count("Old question") == contents.count("Old answer") == 1
    if route_projected:
        assert [message["tool_call_id"] for message in prompt if message["role"] == "tool"] == ["recorded-read"]
    assert "Slash command output" not in contents
    assert contents[-1] == messages[-1]["content"]
    assert chunks.count(DONE) == 1


def test_conversation_retains_visible_answer_after_saved_native_tool_trace():
    from backend.agent.compact_history import conversation
    session = SimpleNamespace(history=[
        {'role': 'user', 'content': 'open the page', 'metadata': {}},
        {'role': 'assistant', 'content': 'The heading is Example Domain.', 'metadata': {
            'clean_v3_turn': [
                {'role': 'assistant', 'content': None, 'tool_calls': [{
                    'id': 'call-1', 'function': {'name': 'private_browser', 'arguments': '{}'},
                }]},
                {'role': 'tool', 'tool_call_id': 'call-1', 'content': 'heading Example Domain'},
            ],
        }},
    ])

    rebuilt = conversation(session, [{'role': 'user', 'content': 'summarize that'}])

    assert rebuilt[-2] == {'role': 'assistant', 'content': 'The heading is Example Domain.'}
    assert rebuilt[-1] == {'role': 'user', 'content': 'summarize that'}


def test_conversation_strips_inline_tool_media_without_dropping_prior_turn():
    from backend.agent.compact_history import conversation
    session = SimpleNamespace(history=[
        {'role': 'user', 'content': 'inspect the page', 'metadata': {}},
        {'role': 'assistant', 'content': 'The heading is Example Domain.', 'metadata': {
            'clean_v3_turn': [
                {'role': 'tool', 'tool_call_id': 'call-1', 'content': 'heading Example Domain'},
                {'role': 'user', 'content': [
                    {'type': 'text', 'text': 'Visual evidence returned by tool execution.'},
                    {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,' + 'x' * 30000}},
                ]},
            ],
        }},
    ])

    rebuilt = conversation(session, [{'role': 'user', 'content': 'summarize that'}])

    assert any(row.get('content') == 'The heading is Example Domain.' for row in rebuilt)
    assert 'base64' not in json.dumps(rebuilt)
    assert any(row.get('content') == 'heading Example Domain' for row in rebuilt)


def test_history_preserves_native_call_result_group_and_current_user():
    saved = [{'role': 'assistant', 'tool_calls': [{'id': 'c1', 'function': {'name': 'manage_notes', 'arguments': '{"action":"list"}'}}]},
             {'role': 'tool', 'tool_call_id': 'c1', 'content': 'notes'},
             {'role': 'assistant', 'content': 'Here are notes.'}]
    session = SimpleNamespace(history=[{'role': 'user', 'content': 'notes'},
                {'role': 'assistant', 'content': 'Here are notes.', 'metadata': {'clean_v3_turn': saved}}])
    result = conversation(session, [{'role': 'user', 'content': 'second one?'}])
    assert result[1:4] == saved
    assert result[-1] == {'role': 'user', 'content': 'second one?'}


def test_history_drops_large_older_turn_without_losing_recent_note_evidence():
    saved = [
        {'role': 'assistant', 'tool_calls': [{'id': 'notes-call', 'function': {
            'name': 'manage_notes', 'arguments': '{"action":"list"}'}}]},
        {'role': 'tool', 'tool_call_id': 'notes-call', 'content': '[fixture-id] Today'},
        {'role': 'assistant', 'content': 'Today'},
    ]
    session = SimpleNamespace(history=[
        {'role': 'user', 'content': 'Calendar'},
        {'role': 'assistant', 'content': 'x' * 23000},
        {'role': 'user', 'content': 'Notes'},
        {'role': 'assistant', 'content': 'Today', 'metadata': {'clean_v3_turn': saved}},
    ])
    result = conversation(session, [{'role': 'user', 'content': 'Delete that note'}])
    assert result[0]['content'] == 'Notes'
    assert result[1:4] == saved


def test_history_character_limit_drops_whole_oversized_reference_turn():
    # Character-budget limitation: availability of the tool alone does not
    # guarantee that an oversized prior result remains in the model context.
    saved = [
        {'role': 'assistant', 'tool_calls': [{'id': 'large-call', 'function': {
            'name': 'manage_notes', 'arguments': '{"action":"list"}'}}]},
        {'role': 'tool', 'tool_call_id': 'large-call', 'content': 'x' * 23000},
    ]
    session = SimpleNamespace(history=[
        {'role': 'user', 'content': 'Notes'},
        {'role': 'assistant', 'content': 'Notes', 'metadata': {'clean_v3_turn': saved}},
    ])
    result = conversation(session, [{'role': 'user', 'content': 'Read the second one'}])
    assert result == [{'role': 'user', 'content': 'Read the second one'}]


def test_history_rehydrates_most_recent_owner_checked_image_for_followup(monkeypatch, tmp_path):
    image_path = tmp_path / 'fixture.png'
    image_path.write_bytes(b'PNG-test-bytes')

    class Uploads:
        def resolve_upload(self, upload_id, owner=None, allow_admin=True):
            assert upload_id == 'a' * 32 + '.png'
            assert owner == 'alice'
            assert allow_admin is False
            return {'path': str(image_path), 'mime': 'image/png', 'name': 'fixture.png'}

        def is_image_file(self, name, mime):
            return mime == 'image/png'

    monkeypatch.setattr('src.tool_utils.get_upload_handler', lambda: Uploads())
    upload_id = 'a' * 32 + '.png'
    session = SimpleNamespace(history=[
        {'role': 'user', 'content': 'What is shown?', 'metadata': {
            'attachments': [{'id': upload_id, 'name': 'fixture.png', 'mime': 'image/png'}],
        }},
        {'role': 'assistant', 'content': 'A test image.', 'metadata': {
            'clean_v3_turn': [{'role': 'assistant', 'content': 'A test image.'}],
        }},
    ])
    result = conversation(session, [{'role': 'user', 'content': 'What color was it?'}], owner='alice')
    image_turn = result[0]
    assert image_turn['role'] == 'user'
    assert image_turn['content'][0] == {'type': 'text', 'text': 'What is shown?'}
    assert image_turn['content'][1]['image_url']['url'].startswith('data:image/png;base64,')
    assert any(block.get('type') == 'text' and f'odysseus://attachment/{upload_id}' in block.get('text', '')
               for block in image_turn['content'])
    assert result[-1] == {'role': 'user', 'content': 'What color was it?'}


def test_history_trims_after_removing_raw_image_bytes(monkeypatch, tmp_path):
    image_path = tmp_path / 'fixture.png'
    image_path.write_bytes(b'PNG-test-bytes')

    class Uploads:
        def resolve_upload(self, upload_id, owner=None, allow_admin=True):
            return {'path': str(image_path), 'mime': 'image/png', 'name': 'fixture.png'}

        def is_image_file(self, name, mime):
            return mime == 'image/png'

    monkeypatch.setattr('src.tool_utils.get_upload_handler', lambda: Uploads())
    upload_id = 'b' * 32 + '.png'
    session = SimpleNamespace(history=[
        {'role': 'user', 'content': [
            {'type': 'text', 'text': 'Inspect this dashboard.'},
            {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,' + 'x' * 30000}},
        ], 'metadata': {'attachments': [{'id': upload_id}]}},
        {'role': 'assistant', 'content': 'Q3 is highest.'},
        {'role': 'user', 'content': 'Save that in a note.', 'metadata': {}},
    ])
    diagnostics = {}
    result = conversation(
        session, [{'role': 'user', 'content': 'Save that in a note.'}],
        owner='alice', diagnostics=diagnostics,
    )
    assert result[0]['content'][1]['type'] == 'image_url'
    assert diagnostics['image_rehydration'] == 'rehydrated'


def test_history_never_rehydrates_image_without_an_authenticated_owner(monkeypatch):
    monkeypatch.setattr('src.tool_utils.get_upload_handler', lambda: (_ for _ in ()).throw(AssertionError('must not resolve')))
    session = SimpleNamespace(history=[
        {'role': 'user', 'content': 'Image marker', 'metadata': {'attachments': [{'id': 'a' * 32 + '.png'}]}},
        {'role': 'assistant', 'content': 'Seen.'},
    ])
    assert conversation(session, [{'role': 'user', 'content': 'Again?'}])[0]['content'] == 'Image marker'


def test_plain_system_wrappers_are_not_conversation_messages():
    assert conversation(None, [{'role': 'system', 'content': 'legacy wrapper'}, {'role': 'user', 'content': 'hi'}]) == [{'role': 'user', 'content': 'hi'}]


def test_open_empty_email_draft_is_still_visible_context():
    message = active_document_context_message(SimpleNamespace(
        id='draft-1', title='Reply to Jordan', language='email', current_content='',
    ))
    assert message['role'] == 'user'
    assert message['metadata']['trusted'] is False
    assert 'Open editor kind: email draft' in message['content']
    assert 'Title: Reply to Jordan' in message['content']
    assert 'Content (currently empty)' in message['content']


def test_active_rich_document_context_replaces_embedded_images():
    message = active_document_context_message(SimpleNamespace(
        id='doc-image',
        title='Illustrated note',
        language='richtext',
        current_content=(
            '<p>Before the image.</p>'
            '<img src="data:image/png;base64,' + ('A' * 10000) + '" alt="Flow chart">'
            '<p>After the image.</p>'
        ),
    ))
    assert '[Image: Flow chart]' in message['content']
    assert 'data:image/png' not in message['content']
    assert 'A' * 1000 not in message['content']
    assert 'Before the image.' in message['content']
    assert 'After the image.' in message['content']
