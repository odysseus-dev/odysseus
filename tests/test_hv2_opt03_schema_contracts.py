"""OPT-03 regressions: pre-validation normalization and recoverable schema/policy errors."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading

import pytest

from src.agent_loop import stream_agent_loop
from src.agent_runtime.authority import bind_request_authority, create_request_authority
from src.agent_runtime.canonical_engine import CandidateRound, validate_batch
from src.agent_runtime.canonical_selection import candidate_enrollment
from src.tool_policy import ToolPolicy
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
from src.turn_contract import resolve_turn_contract


@pytest.mark.parametrize("args", [
    {}, {"title": "Draft"}, {"title": " ", "content": ""},
    {"title": "Draft", "content": False}, {"title": "Draft", "language": True, "content": ""},
    '{"title":"Draft","content":"","content":"Other"}', '{"title":"Draft","content":',
])
def test_document_function_converter_rejects_malformed_structure(args):
    from src.tool_schemas import function_call_to_tool_block

    assert function_call_to_tool_block("create_document", args) is None


def test_legacy_document_proposals_preserve_field_boundaries():
    from src.agent_tools.document_tools import _parse_document_creation
    from src.tool_parsing import parse_tool_blocks

    draft = _parse_document_creation("markdown")
    assert (draft.title, draft.language, draft.content) == ("markdown", "markdown", "")
    blank_title, = parse_tool_blocks("```create_document\n\nmarkdown\nBody\n```")
    with pytest.raises(ValueError, match="nonblank title"):
        _parse_document_creation(blank_title.content)
    draft = _parse_document_creation("<title>Draft</title><content> \n </content>")
    assert draft.content == " \n "
    raw = json.dumps({"function": {
        "name": "create_document", "arguments": '{"title":"Draft","content":"","content":"Other"}',
    }})
    assert parse_tool_blocks(raw) == []
    duplicate = '<tool_call>{"name":"create_document","arguments":{"title":"A","title":"B","content":""}}</tool_call>'
    assert parse_tool_blocks(duplicate) == []
    valid, = parse_tool_blocks(
        '<tool_call><invoke name="create_document"><parameter name="title">Draft</parameter>'
        '<parameter name="content"> \n </parameter></invoke></tool_call>',
    )
    assert _parse_document_creation(valid.content).content == " \n "


@pytest.mark.parametrize("bad_args", [
    '{"query":"first","query":"second"}',
    '{"query":"first","extra":{"limit":5,"limit":6}}',
    '{"query":"first","limit":NaN}',
    '{"query":"first","limit":1e999}',
    {"query": "first", "extra": {"limit": float("inf")}},
])
def test_native_converter_rejects_strict_json_contract_violations(bad_args):
    from src.tool_schemas import function_call_to_tool_block

    assert function_call_to_tool_block("web_search", bad_args) is None


def test_strict_native_decoder_preserves_empty_no_argument_schema():
    from src.tool_schemas import function_call_to_tool_block

    assert function_call_to_tool_block("get_workspace", "{}") is not None
    assert function_call_to_tool_block("get_workspace", "") is not None
    assert function_call_to_tool_block("get_workspace", '{"unused":1e999}') is None


@pytest.mark.parametrize("markup", [
    '```web_search\n{"query":"first","query":"second"}\n```',
    '<tool_call><web_search>{"query":"first","query":"second"}</web_search></tool_call>',
    '<｜tool▁call▁begin｜>web_search<｜tool▁sep｜>{"query":"first","query":"second"}<｜tool▁call▁end｜>',
    '<|tool_call|>call:web_search{"query":"first","query":"second"}<|tool_call|>',
])
def test_compatibility_ingress_rejects_duplicate_json_keys(markup):
    from src.tool_parsing import parse_tool_blocks

    assert parse_tool_blocks(markup) == []


def test_raw_openai_text_ingress_rejects_nonfinite_arguments():
    from src.tool_parsing import parse_tool_blocks

    raw = '{"function":{"name":"web_search","arguments":"{\\"query\\":\\"x\\",\\"limit\\":Infinity}"}}'
    assert parse_tool_blocks(raw) == []


def test_raw_openai_text_ingress_rejects_malformed_arguments_for_empty_tool():
    from src.tool_parsing import parse_tool_blocks

    raw = json.dumps({"function": {"name": "get_workspace", "arguments": "{"}})
    assert parse_tool_blocks(raw) == []


def test_structured_document_human_language_alias_does_not_pollute_body():
    from src.agent_tools.document_tools import _parse_document_creation
    from src.tool_schemas import function_call_to_tool_block

    block = function_call_to_tool_block(
        "create_document", '{"title":"Repair Notes","language":"en","content":"Body"}',
    )
    assert block is not None
    draft = _parse_document_creation(block.content)
    assert (draft.title, draft.language, draft.content) == ("Repair Notes", "markdown", "Body")


def test_strict_json_boundary_preserves_supported_compatibility_recovery():
    from src.tool_parsing import parse_tool_blocks

    search, = parse_tool_blocks('<tool_call><web_search>latest weather</web_search></tool_call>')
    assert search.content == "latest weather"
    gemma, = parse_tool_blocks('<|tool_call|>call:web_search{query: "latest weather"}<|tool_call|>')
    assert gemma.content == "latest weather"


class _SequencedProvider:
    def __init__(self, responses: list[list[dict]]) -> None:
        outer = self
        self._responses = list(responses)
        self.calls: list[dict] = []

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                outer.calls.append(body)
                idx = min(len(outer.calls) - 1, len(outer._responses) - 1)
                frames = outer._responses[idx]
                payload = "".join(
                    f"data: {json.dumps(f)}\n\n" if isinstance(f, dict) else f
                    for f in frames
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}/v1"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _enable_canonical_env(monkeypatch) -> None:
    from core.database import engine
    from src.agent_runtime.tool_policy_authority import initialize_tool_policy

    monkeypatch.setenv("ODYSSEUS_HV2_ACTIVATE", "1")
    monkeypatch.setenv("ODYSSEUS_CANONICAL_ENGINE_CANDIDATE", "1")
    monkeypatch.setenv("ODYSSEUS_HELD_NATIVE_AUTHORITY_ENABLED", "1")
    monkeypatch.setenv("AUTH_ENABLED", "1")
    monkeypatch.setenv("LOCALHOST_BYPASS", "false")
    monkeypatch.setenv("WEB_CONCURRENCY", "1")
    initialize_tool_policy(engine)


@pytest.mark.parametrize("extra", [
    {"content": "Untitled"}, {"body": "Legacy"}, {"items": [{"text": "Milk"}]},
    {"title": "Title", "content": "Body"}, {"text": "Draft", "session_id": "s1"},
])
def test_note_creation_preserves_supported_fields_and_rejects_unknown_ones(extra):
    schema = [s for s in FUNCTION_TOOL_SCHEMAS if s["function"]["name"] == "manage_notes"]
    call = {"id": "n", "name": "manage_notes", "arguments": json.dumps({"action": "create", **extra})}
    proposal = CandidateRound(native_seen=True, calls=[call])
    [(_, block)] = validate_batch(proposal, schema, set())
    assert json.loads(block.content) == {"action": "add", **extra}
    call["arguments"] = json.dumps({"action": "add", **extra, "private-key": "private-value"})
    with pytest.raises(ValueError, match="remove unsupported fields") as exc:
        validate_batch(proposal, schema, set())
    assert "private" not in str(exc.value)


def test_opt03_validate_batch_normalizes_before_schema_validation():
    rr = CandidateRound()
    rr.native_seen = True
    rr.calls = [
        {"id": "c1", "name": "app_api", "arguments": json.dumps({"path": "/api/cookbook/gpus"})},
    ]
    app_api_schema = [s for s in FUNCTION_TOOL_SCHEMAS if s["function"]["name"] == "app_api"]
    batch = validate_batch(rr, app_api_schema, set())
    assert len(batch) == 1
    assert batch[0][1].tool_type == "app_api"

    rr2 = CandidateRound()
    rr2.native_seen = True
    rr2.calls = [
        {
            "id": "c2",
            "name": "api_call",
            "arguments": json.dumps({"integration": "Gitea", "method": "get", "path": "/api/v1/user"}),
        },
    ]
    api_call_schema = [s for s in FUNCTION_TOOL_SCHEMAS if s["function"]["name"] == "api_call"]
    batch2 = validate_batch(rr2, api_call_schema, set())
    assert len(batch2) == 1
    assert batch2[0][1].tool_type == "api_call"


@pytest.mark.asyncio
async def test_opt03_unoffered_tool_returns_recoverable_error_and_recovers(monkeypatch, tmp_path):
    _enable_canonical_env(monkeypatch)
    ws = tmp_path / "ws"
    ws.mkdir()
    provider = _SequencedProvider([
        [
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_1", "function": {"name": "bash", "arguments": "{\"command\":\"ls\"}"}}]}}]},
            {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
            "data: [DONE]\n\n",
        ],
        [
            {"choices": [{"delta": {"content": "Recovered without unoffered tool."}}]},
            {"choices": [{"delta": {}, "finish_reason": "stop"}]},
            "data: [DONE]\n\n",
        ],
    ])
    try:
        contract = resolve_turn_contract(
            capabilities=["unknown"],
            schemas=FUNCTION_TOOL_SCHEMAS,
            policy=ToolPolicy(),
        )
        authority = create_request_authority("Say hi", owner="alice", session_id="sess-1", workspace=str(ws))
        events = []
        with bind_request_authority(authority), candidate_enrollment():
            async for chunk in stream_agent_loop(
                endpoint_url=provider.url,
                model="test-model",
                messages=[{"role": "user", "content": "Say hi"}],
                headers={},
                turn_contract=contract,
                session_id="sess-1",
                owner="alice",
                disabled_tools=(),
                request_authority=authority,
                max_rounds=3,
            ):
                events.append(chunk)

        assert len(provider.calls) == 2, f"events={events}"
        assert any("Tool is outside the offered schema" in e for e in events)
        assert any("Recovered without unoffered tool." in e for e in events)
        assert not any('"status": 502' in e for e in events)
    finally:
        provider.close()


@pytest.mark.asyncio
async def test_opt03_invalid_args_exhaust_round_limit_cleanly(monkeypatch, tmp_path):
    _enable_canonical_env(monkeypatch)
    ws = tmp_path / "ws"
    ws.mkdir()
    bad_call = [
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_bad", "function": {"name": "update_plan", "arguments": "{}"}}]}}]},
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
        "data: [DONE]\n\n",
    ]
    provider = _SequencedProvider([bad_call, bad_call])
    try:
        contract = resolve_turn_contract(
            capabilities=["shell_files"],
            schemas=FUNCTION_TOOL_SCHEMAS,
            policy=ToolPolicy(),
            workspace=str(ws),
        ) if False else resolve_turn_contract(
            capabilities=["shell_files"],
            schemas=FUNCTION_TOOL_SCHEMAS,
            policy=ToolPolicy(),
        )
        authority = create_request_authority("List files", owner="alice", session_id="sess-1", workspace=str(ws))
        events = []
        with bind_request_authority(authority), candidate_enrollment():
            async for chunk in stream_agent_loop(
                endpoint_url=provider.url,
                model="test-model",
                messages=[{"role": "user", "content": "List files"}],
                headers={},
                turn_contract=contract,
                session_id="sess-1",
                owner="alice",
                disabled_tools=(),
                request_authority=authority,
                max_rounds=2,
            ):
                events.append(chunk)

        # Two rounds, and one more in which the model answers without tools.
        assert len(provider.calls) == 3, f"events={events}"
        assert any("provide required fields plan" in e for e in events)
        assert any("The same tool call failed again" in e for e in events)
        assert not any('"status": 502' in e for e in events)
    finally:
        provider.close()


@pytest.mark.asyncio
async def test_opt03_policy_blocked_required_op_does_not_502(monkeypatch, tmp_path):
    _enable_canonical_env(monkeypatch)
    monkeypatch.setattr("src.tool_execution._owner_is_admin", lambda owner: True)
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.txt").write_text("secret")
    provider = _SequencedProvider([])
    try:
        contract = resolve_turn_contract(
            capabilities=["shell_files"],
            schemas=FUNCTION_TOOL_SCHEMAS,
            policy=ToolPolicy(),
            required_tools=["read_file"],
        )
        authority = create_request_authority(
            "Say hello", owner="alice", session_id="sess-1", workspace=str(ws),
            policy=ToolPolicy(disabled_tools=frozenset({"read_file"})),
        )
        events = []
        with bind_request_authority(authority), candidate_enrollment():
            async for chunk in stream_agent_loop(
                endpoint_url=provider.url,
                model="test-model",
                messages=[{"role": "user", "content": "Say hello"}],
                headers={},
                turn_contract=contract,
                session_id="sess-1",
                owner="alice",
                disabled_tools=(),
                request_authority=authority,
                max_rounds=3,
            ):
                events.append(chunk)

        assert provider.calls == []
        assert any('"reason": "tools_unavailable"' in e for e in events)
        assert all("secret" not in e for e in events)
        assert not any("Required turn operations were not successfully performed" in e for e in events)
        assert not any('"status": 502' in e for e in events)
    finally:
        provider.close()


def test_tagged_document_keeps_original_unicode_offsets_and_body():
    from src.agent_tools.document_tools import _parse_document_creation

    body = " \nİß🙂<title>A</title><language>x</language>\r\n "
    draft = _parse_document_creation(
        f"\u2003<CONTENT>{body}</Content> \n<TiTLe>  İß  </TITLE>\t<Language> HTML </LANGUAGE> "
    )
    assert (draft.title, draft.language, draft.content) == ("İß", "html", body)
    assert _parse_document_creation("<title>T</TİTLE><content></content>").title == "T"


@pytest.mark.parametrize("raw", [
    "<title>a" * 100_000,
    "<title>a</title><content>" + "z" * 1_000_000,
    "<title>a</title><CONTENT><content>x</content></CONTENT>",
    "<title>a<language>x</language></title><content></content>",
    "<title>a</title><content>x</content><Title>b</Title>",
    "<title>a</title><content>x</content>extra",
    "<title >a</title><content>x</content>",
    "</title><content>x</content>",
], ids=["repeated", "missing-end", "nested-body", "nested-title", "duplicate", "suffix", "space", "closing"])
def test_tagged_document_rejects_malformed_sequence(raw):
    from src.agent_tools.document_tools import _parse_document_creation

    with pytest.raises(ValueError):
        _parse_document_creation(raw)


@pytest.mark.parametrize("name,args", [
    ("create_document", {"title": "Draft", "content": "Body", "formats": "private"}),
    ("write_file", {"path": "a", "content": "Body", "append": True}),
    ("write_file", {"command": "a\nBody", "content": "private"}),
])
@pytest.mark.parametrize("native", [False, True])
def test_unconsumed_effect_arguments_reject_entire_batch(name, args, native):
    items = [{"name": "create_document", "arguments": {"title": "Valid", "content": "Body"}},
             {"name": name, "arguments": args}]
    if native:
        proposal = CandidateRound(native_seen=True, calls=[
            dict(id=str(i), name=item["name"], arguments=json.dumps(item["arguments"]))
            for i, item in enumerate(items)])
    else:
        proposal = CandidateRound(text="".join("<tool_call>" + json.dumps(item) + "</tool_call>" for item in items))
    dispatched = {"prior"}
    with pytest.raises(ValueError, match=name) as exc:
        validate_batch(proposal, FUNCTION_TOOL_SCHEMAS, dispatched)
    assert dispatched == {"prior"}
    assert "private" not in str(exc.value) and "formats" not in str(exc.value)


@pytest.mark.parametrize("name,args", [
    ("create_document", {"title": "Draft", "content": "Body"}),
    ("create_document", {"title": "Draft", "content": "Body", "language": "en"}),
    ("write_file", {"command": "a\nBody"}),
])
def test_effect_field_checks_allow_legacy_and_optional_shapes(name, args):
    call = dict(id="ok", name=name, arguments=json.dumps(args))
    [(_, block)] = validate_batch(CandidateRound(native_seen=True, calls=[call]), FUNCTION_TOOL_SCHEMAS, set())
    if name == "write_file":
        assert block.content == "a\nBody"
    else:
        assert json.loads(block.content) == {"title": "Draft", "content": "Body"}


def _proposal(name, args, native=True):
    if native:
        call = dict(id="proposal", name=name, arguments=json.dumps(args))
        return CandidateRound(native_seen=True, calls=[call])
    item = json.dumps({"name": name, "arguments": args})
    return CandidateRound(text=f"<tool_call>{item}</tool_call>")


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("name, args, index, hint", [
    ("manage_notes", {"action": "create", "content": "text"}, 3, "title"),
    ("create_document", {"title": "T", "content": ""}, 3, "language"),
    ("write_file", {"path": "target"}, 2, "content"),
])
def test_bad_field_feedback_locates_the_first_key_without_echoing_input(name, args, index, hint, native):
    from src.agent_runtime.canonical_engine import RunValidationError

    args["private" * 1000] = ["secret"]
    args["another"] = False
    with pytest.raises(RunValidationError) as rejected:
        validate_batch(_proposal(name, args, native), FUNCTION_TOOL_SCHEMAS, set())
    message = str(rejected.value)
    assert f"field #{index}" in message and hint in message
    assert len(message) < 280 and all(word not in message for word in ("private", "secret", "another"))


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("name", ["read_file", "write_file"])
@pytest.mark.parametrize("path", ["one\ntwo", "one\rtwo", "   "])
def test_line_transport_cannot_change_file_targets(name, path, native):
    args = {"path": path}
    if name == "write_file":
        args["content"] = "body"
    with pytest.raises(ValueError, match="path"):
        validate_batch(_proposal(name, args, native), FUNCTION_TOOL_SCHEMAS, set())


@pytest.mark.parametrize("name", ["read_file", "write_file"])
def test_object_shaped_filename_stays_a_path(name):
    args = {"path": '{"path":"other"}'}
    if name == "write_file":
        args["content"] = "body"
    [(_, block)] = validate_batch(_proposal(name, args), FUNCTION_TOOL_SCHEMAS, set())
    assert json.loads(block.content) == args


@pytest.mark.parametrize("name, args, destination", [
    ("read_file", {"path": "https://example.invalid/a"}, "web_fetch"),
    ("read_file", {"path": "picture.png"}, "inspect_media"),
    ("web_fetch", {"url": "file:///workspace/index.html"}, "private_browser"),
])
def test_legacy_read_redirect_requires_offered_native_destination(name, args, destination):
    proposal = _proposal(name, args)
    schemas = [s for s in FUNCTION_TOOL_SCHEMAS if s["function"]["name"] == name]
    with pytest.raises(ValueError, match="offered"):
        validate_batch(proposal, schemas, set())
    with pytest.raises(ValueError, match="offered"):
        validate_batch(proposal, FUNCTION_TOOL_SCHEMAS, set(), external_names={destination})
    [(_, block)] = validate_batch(proposal, FUNCTION_TOOL_SCHEMAS, set())
    assert block.tool_type == destination


@pytest.mark.parametrize("answer", [
    "DeepSeek streams its tool calls in a markup called DSML.",
    "Some XML formats wrap each call in an `<invoke name=\"tool\">` element.",
    "Some models emit a [TOOL_CALL] marker, others a <tool_code> tag.",
    "Hermes models use `<tool_call>` tags.",
    "```xml\n<invoke name=\"read_file\"><parameter name=\"path\">x</parameter></invoke>\n```",
])
def test_an_answer_that_names_a_tool_call_format_is_prose(answer):
    assert validate_batch(CandidateRound(text=answer), FUNCTION_TOOL_SCHEMAS, set()) == []


@pytest.mark.parametrize("answer", [
    '<invoke name="read_file"></invoke>',
    '<｜｜DSML｜｜tool_calls><｜｜DSML｜｜invoke name="read_file"></｜｜DSML｜｜invoke>',
    '<|DSML|invoke name="read_file">',
    '[TOOL_CALL] read_file({"path":"x"})',
    '[TOOL_CALL]{tool: "shell", command: "ls"}[/TOOL_CALL]',
    '<tool_code>{"tool": "shell"}</tool_code>',
    '<tool_code>print(read_file("x"))',
    'Reading it now. <tool_call>{"name":"read_file","arguments":{"path":"x"}}',
])
def test_an_unsupported_or_incomplete_textual_call_still_fails_the_batch(answer):
    with pytest.raises(ValueError, match="Incomplete or unsupported textual tool batch"):
        validate_batch(CandidateRound(text=answer), FUNCTION_TOOL_SCHEMAS, set())


@pytest.mark.parametrize("action", ["add", "update"])
@pytest.mark.parametrize("content", [None, "", "   "])
def test_requested_body_cannot_be_omitted(action, content):
    from src.agent_runtime.canonical_engine import _requests_note_body
    assert _requests_note_body("Create a note titled Trip with content Bring the map.")
    assert not _requests_note_body("Create an empty note called Trip.")
    schema = [s for s in FUNCTION_TOOL_SCHEMAS if s["function"]["name"] == "manage_notes"]
    args = {"action": action, "title": "Trip"}
    if content is not None:
        args["content"] = content
    proposal = CandidateRound(native_seen=True, calls=[
        {"id": "n", "name": "manage_notes", "arguments": json.dumps(args)}])
    with pytest.raises(ValueError, match="requested note body"):
        validate_batch(proposal, schema, set(), note_body_required=True)
    assert validate_batch(proposal, schema, set())


@pytest.mark.parametrize("args", [
    # "Create Side with the content Lisbon, and pin my existing note Trip":
    # the pin is its own operation and has no body to supply.
    {"action": "update", "id": "n1", "pinned": True},
    {"action": "update", "id": "n1", "archived": True},
    {"action": "update", "id": "n1", "label": "travel"},
    {"action": "update", "id": "n1", "checklist_items": [{"text": "milk", "done": True}]},
    {"action": "add", "title": "Shop", "checklist_items": [{"text": "milk"}]},
])
def test_requested_body_does_not_refuse_a_call_with_its_own_change(args):
    schema = [s for s in FUNCTION_TOOL_SCHEMAS if s["function"]["name"] == "manage_notes"]
    proposal = CandidateRound(native_seen=True, calls=[
        {"id": "n", "name": "manage_notes", "arguments": json.dumps(args)}])
    assert validate_batch(proposal, schema, set(), note_body_required=True)


@pytest.mark.parametrize("args", [
    {"action": "update", "id": "n1", "title": "Trip"},
    {"action": "add", "title": "Trip", "note_type": "note"},
])
def test_requested_body_is_still_required_when_the_call_changes_nothing_else(args):
    schema = [s for s in FUNCTION_TOOL_SCHEMAS if s["function"]["name"] == "manage_notes"]
    proposal = CandidateRound(native_seen=True, calls=[
        {"id": "n", "name": "manage_notes", "arguments": json.dumps(args)}])
    with pytest.raises(ValueError, match="requested note body"):
        validate_batch(proposal, schema, set(), note_body_required=True)


def test_mixed_example_and_call_preserve_original_json():
    example = '<tool_call>{"name":"read_file","arguments":{"path":"example"}}</tool_call>'
    content = "Use `code` or call:create_document{} as a literal."
    call = {"name": "create_document", "arguments": {"title": "Syntax", "content": content}}
    text = "```xml\n" + example + "\n```\n<tool_call>" + json.dumps(call) + "</tool_call>"
    [(validated, _)] = validate_batch(CandidateRound(text=text), FUNCTION_TOOL_SCHEMAS, set())
    assert json.loads(validated["arguments"]) == call["arguments"]
