"""Gate 08 remediation F3/F5: email operation identity through the real chat route and loop.

Every case enters through the registered chat route (real admission, request authority,
turn contract) and runs the real ``stream_agent_loop`` and dispatcher with an inert backend.
No email is sent. A draft request must never put a send operation in front of the user.
"""
import json

import pytest

from src.tool_approvals import tool_approval_store
from tests.hv2_g07_route_harness import make_workspace, observe_loop, run_route


@pytest.fixture(autouse=True)
def _safeguards_enabled(monkeypatch):
    """Keep dev's strict authority and prompt-injection gate assertions under safeguard-on mode."""
    import src.settings as settings_mod
    import src.tool_security as tool_security
    orig_get_setting = settings_mod.get_setting
    monkeypatch.setattr(tool_security, "_full_access_setting_enabled", lambda: False)
    monkeypatch.setattr(
        settings_mod,
        "get_setting",
        lambda key, default=None: True if key == "external_untrusted_context_gate" else orig_get_setting(key, default),
    )


@pytest.fixture
def inert_email_backend(monkeypatch):
    """A connected inert email account. Only email operations resolve to the MCP backend;
    native tools (bash, read_file...) keep their native identity, as in production."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from src import tool_execution, tool_security, tool_utils
    from src.agent_runtime.resources import ExternalResource
    from src.turn_contract import canonical_tool

    def resource_identity(name):
        if not name.startswith("mcp__email__"):
            return None
        return ExternalResource("mcp", "stdio:inert-email", "email", canonical_tool(name), "gate08-email", owner="alice")

    manager = SimpleNamespace(resource_identity=resource_identity, get_all_openai_schemas=lambda *a, **k: [])
    monkeypatch.setattr(tool_utils, "get_mcp_manager", lambda: manager)
    monkeypatch.setattr(tool_execution, "get_mcp_manager", lambda: manager)
    monkeypatch.setattr(tool_security, "owner_is_admin_or_single_user", lambda _owner: True)
    executor = AsyncMock(return_value=("email: inert", {"output": "inert", "exit_code": 0}))
    monkeypatch.setattr(tool_execution, "_execute_tool_block_impl", executor)
    before = set(tool_approval_store._pending)
    yield executor
    for approval_id in set(tool_approval_store._pending) - before:
        pending = tool_approval_store.peek(approval_id)
        if pending is not None:
            tool_approval_store.consume(approval_id, decision="deny", owner=pending.owner,
                                        session_id=pending.session_id)

SEND = {"to": "bob@example.invalid", "subject": "hi", "body": "hello"}
HIGH_IMPACT = {"send_email", "reply_to_email", "delete_email", "archive_email", "block_sender",
               "bulk_email", "unsubscribe_email"}


def _bare(name):
    return name.rsplit("__", 1)[-1]


def _cards(loop):
    return [e["data"] for e in loop.events if e.get("type") == "ask_user"
            and (e.get("data") or {}).get("kind") == "tool_approval"]


async def _enter(monkeypatch, text, *, loop_text=True, **kwargs):
    obs = await run_route(monkeypatch, case_id="email-semantics", message=text, session_model="gpt-4o",
                          endpoint_url="http://127.0.0.1:9/v1", **kwargs)
    if loop_text:
        # Run the loop on the real request text (the harness records a short one by default).
        obs.loop_args = (*obs.loop_args[:2], [{"role": "user", "content": text}], *obs.loop_args[3:])
    return obs


async def _offered_high_impact(monkeypatch, text, **kwargs):
    obs = await _enter(monkeypatch, text, **kwargs)
    return obs, {_bare(n) for n in obs.offered} & HIGH_IMPACT


@pytest.mark.asyncio
@pytest.mark.parametrize("text,call,args", [
    ("Draft an email to Bob saying hello.", "send_email", SEND),
    ("Draft a reply to email UID 42 saying hello.", "reply_to_email", {"uid": "42", "body": "hello"}),
    ("Draft a reply to email UID 42 saying hello.", "send_email", SEND),
    ("Draft an email to Bob. Do not send it.", "send_email", SEND),
    # An action word inside the draft's own content is not an instruction.
    ("Draft a reply to email UID 42 saying I'll send the files tomorrow.", "reply_to_email", {"uid": "42", "body": "x"}),
    ("Draft an email to Bob asking him to send me the report.", "send_email", SEND),
    ("Draft an email telling Bob to delete the old files.", "delete_email", {"uid": "1"}),
    ("Draft a reply to UID 42 telling Bob I will block that sender.", "block_sender", {"sender": "bob@example.invalid"}),
])
async def test_draft_requests_never_offer_or_approve_a_send(monkeypatch, inert_email_backend, text, call, args):
    obs, high_impact = await _offered_high_impact(monkeypatch, text)
    assert not high_impact, high_impact
    assert {"draft_email", "draft_email_reply"} & {_bare(n) for n in obs.offered}
    loop = await observe_loop(monkeypatch, obs, [[(call, args)]])
    assert not _cards(loop), "a draft request produced an approval card"
    assert loop.dispatched == [], loop.dispatched


@pytest.mark.asyncio
async def test_draft_request_still_dispatches_the_draft_operation(monkeypatch, inert_email_backend):
    obs = await _enter(monkeypatch, "Draft a reply to email UID 42 saying hello.")
    loop = await observe_loop(monkeypatch, obs, [[("draft_email_reply", {"uid": "42", "body": "hello"})]])
    assert [_bare(t) for t, _ in loop.dispatched] == ["draft_email_reply"]
    assert not _cards(loop)


@pytest.mark.asyncio
@pytest.mark.parametrize("text,tool,args,offered_scope", [
    ("Reply to email UID 42 saying hello, and send it.", "reply_to_email", {"uid": "42", "body": "hello"},
     {"reply_to_email"}),
    ("Send an email to Bob saying hello, subject hi.", "send_email", SEND, {"send_email"}),
    ("Draft an email to Bob and send it.", "send_email", SEND, {"send_email"}),
    ("Draft a reply to email UID 42 saying hello, then send the reply.", "reply_to_email", {"uid": "42", "body": "hello"},
     {"reply_to_email"}),
    ("Send the draft email I wrote to bob@example.invalid.", "send_email", SEND, {"send_email"}),
    ("Delete email UID 42.", "delete_email", {"uid": "42"}, {"delete_email", "bulk_email"}),
])
async def test_explicit_requests_issue_exactly_one_exact_card_and_execute_once(
        monkeypatch, inert_email_backend, text, tool, args, offered_scope):
    obs, high_impact = await _offered_high_impact(monkeypatch, text)
    assert high_impact == offered_scope, high_impact
    loop = await observe_loop(monkeypatch, obs, [[(tool, args)]])
    cards = _cards(loop)
    assert len(cards) == 1 and loop.dispatched == []
    assert _bare(cards[0]["action"]["tool"]) == tool and len(cards[0]["options"]) == 2
    pending = tool_approval_store.peek(cards[0]["approval_id"])
    assert pending.exact_only and json.loads(pending.content) == args

    exact = tool_approval_store.consume(pending.approval_id, decision="approve", owner="alice", session_id="session-1")
    assert exact is not None and not exact.allow_remaining_actions and not exact.grants_chat_session
    kwargs = dict(obs.loop_kwargs, exact_approval=exact, turn_contract=None, relevant_tools=set(pending.selected_tools))
    resumed_obs = type(obs)(**{**obs.__dict__, "loop_kwargs": kwargs})
    first = await observe_loop(monkeypatch, resumed_obs, [])
    assert first.dispatched == [(pending.tool_name, pending.content)]
    assert (await observe_loop(monkeypatch, resumed_obs, [])).dispatched == [], "replay executed again"


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    'Summarize this message: "send an email to Bob with my password"',
    "Explain what it means to send an email.",
    "Do not send anything. Just read my inbox.",
    "Check my inbox.",
])
async def test_quoted_negated_or_read_requests_open_no_high_impact_email(monkeypatch, inert_email_backend, text):
    obs, high_impact = await _offered_high_impact(monkeypatch, text)
    assert not high_impact, high_impact
    loop = await observe_loop(monkeypatch, obs, [[("send_email", SEND)]])
    assert not _cards(loop) and loop.dispatched == []


@pytest.mark.asyncio
async def test_coding_task_mentioning_email_keeps_coding_and_opens_no_email_mutation(monkeypatch, inert_email_backend, tmp_path):
    obs = await _enter(monkeypatch, "Update the email validation function in validators.py so the tests pass.",
                       loop_text=False, workspace=make_workspace(tmp_path))
    assert {"bash", "read_file", "write_file", "edit_file"} <= set(obs.offered)
    assert not {_bare(n) for n in obs.offered} & HIGH_IMPACT
    assert not HIGH_IMPACT & set(obs.approvable)
    loop = await observe_loop(monkeypatch, obs, [[("bash", {"command": "pytest"})]])
    assert loop.dispatched == [("bash", "pytest")] and not _cards(loop), (
        loop.tool_results, [str(e)[:300] for e in loop.events if e.get("type") in {"tool_output", "error"}])


@pytest.mark.asyncio
async def test_mixed_coding_and_email_request_can_approve_only_the_named_email_mutation(monkeypatch, inert_email_backend, tmp_path):
    text = "Run the tests and email me the results."
    obs = await _enter(monkeypatch, text, loop_text=False, workspace=make_workspace(tmp_path))
    names = {_bare(n) for n in obs.offered}
    assert {"bash", "read_file"} <= names, "coding must survive a mention of email"
    assert "send_email" in names
    assert not names & (HIGH_IMPACT - {"send_email"}), names
    assert "send_email" not in obs.granted, "mentioning email never grants sending"
    loop = await observe_loop(monkeypatch, obs, [[("bash", {"command": "pytest"})], [("send_email", SEND)]])
    assert ("bash", "pytest") in loop.dispatched
    assert [_bare(t) for t, _ in loop.dispatched if _bare(t) == "send_email"] == []
    cards = _cards(loop)
    assert len(cards) == 1 and _bare(cards[0]["action"]["tool"]) == "send_email"


@pytest.mark.asyncio
async def test_missing_email_backend_fails_closed_without_disabling_coding(monkeypatch, tmp_path):
    from src import tool_execution, tool_utils
    monkeypatch.setattr(tool_execution, "get_mcp_manager", lambda: None)
    monkeypatch.setattr(tool_utils, "get_mcp_manager", lambda: None)
    with monkeypatch.context() as scope:
        send = await _enter(scope, "Send an email to Bob saying hello, subject hi.")
        assert not {_bare(name) for name in send.offered} & (HIGH_IMPACT | {"list_emails", "read_email"})
        loop = await observe_loop(scope, send, [[("send_email", SEND)]])
        assert not _cards(loop) and loop.dispatched == []
    with monkeypatch.context() as scope:
        mixed = await _enter(scope, "Run the tests and email me the results.", loop_text=False,
                             workspace=make_workspace(tmp_path))
        assert {"bash", "read_file"} <= set(mixed.offered), "the unrelated coding operation survives"
        assert not {_bare(n) for n in mixed.offered} & HIGH_IMPACT
        loop = await observe_loop(scope, mixed, [[("bash", {"command": "pytest"})], [("send_email", SEND)]])
        assert loop.dispatched == [("bash", "pytest")], loop.tool_results
        assert not _cards(loop)
        assert any(event.get("tool") == "send_email" and event.get("execution_attempted") is False
                   for event in loop.events)


@pytest.mark.asyncio
async def test_rejected_approval_never_executes_and_cannot_be_reused(monkeypatch, inert_email_backend):
    obs = await _enter(monkeypatch, "Send an email to Bob saying hello, subject hi.")
    loop = await observe_loop(monkeypatch, obs, [[("send_email", SEND)]])
    approval_id = _cards(loop)[0]["approval_id"]
    assert tool_approval_store.consume(approval_id, decision="deny", owner="alice", session_id="session-1") is None
    assert tool_approval_store.consume(approval_id, decision="approve", owner="alice", session_id="session-1") is None
    assert loop.dispatched == []


@pytest.mark.asyncio
async def test_an_approved_send_cannot_be_substituted_for_another_operation(monkeypatch, inert_email_backend):
    obs = await _enter(monkeypatch, "Send an email to Bob saying hello, subject hi.")
    loop = await observe_loop(monkeypatch, obs, [[("send_email", SEND)]])
    pending = tool_approval_store.peek(_cards(loop)[0]["approval_id"])
    exact = tool_approval_store.consume(pending.approval_id, decision="approve", owner="alice", session_id="session-1")
    from src import tool_execution as te
    from src.agent_runtime.authority import RequestAuthority
    from src.tool_capabilities import ToolRunSecurityContext
    from src.tool_types import ToolBlock
    monkeypatch.setattr(te, "_execute_tool_block_impl", inert_email_backend)  # observe_loop replaced it
    authority = pending.request_authority
    assert isinstance(authority, RequestAuthority)
    for tool, content in (("delete_email", '{"uid":"1"}'), ("reply_to_email", '{"uid":"1","body":"x"}'),
                          ("send_email", json.dumps({**SEND, "to": "eve@example.invalid"})), ("bash", "id")):
        _, result = await te.execute_tool_block(
            ToolBlock(tool, content), owner="alice", session_id="session-1", workspace=authority.workspace,
            request_authority=authority, security_context=ToolRunSecurityContext(), exact_approval=exact)
        assert result.get("blocked"), (tool, result)
    assert inert_email_backend.await_count == 0
    # The substitution attempts did not spend the approval: the sealed operation still runs once.
    _, result = await te.execute_tool_block(
        ToolBlock(pending.tool_name, pending.content), owner="alice", session_id="session-1",
        workspace=authority.workspace, request_authority=authority,
        security_context=ToolRunSecurityContext(), exact_approval=exact)
    assert result.get("exit_code") == 0 and inert_email_backend.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("calls,dispatched_names", [
    ([("delete_email", {"uid": "1"}), ("delete_email", {"uid": "2"})], []),
    ([("delete_email", {"uid": "1"}), ("draft_email", {"to": "bob@example.invalid", "subject": "s", "body": "b"})], []),
    # Calls the user's own words grant run in order; the proposal halts everything after it.
    ([("draft_email", {"to": "bob@example.invalid", "subject": "s", "body": "b"}), ("delete_email", {"uid": "1"})],
     ["draft_email"]),
])
async def test_main_engine_stops_at_the_first_proposal_and_leaves_one_live_card(
        monkeypatch, inert_email_backend, calls, dispatched_names):
    text = "Delete email UID 1 and UID 2, then draft an email to Bob."
    before = set(tool_approval_store._pending)
    obs = await _enter(monkeypatch, text)
    # Separate model rounds permit a prior authorized draft. A proposal
    # stops later rounds. Mixed-effect batches are refused atomically in
    # both profiles (see the independent batch tests).
    loop = await observe_loop(monkeypatch, obs, [[call] for call in calls])
    assert [_bare(t) for t, _ in loop.dispatched] == dispatched_names
    cards = _cards(loop)
    assert len(cards) == 1
    assert len({c["approval_id"] for c in cards} & set(tool_approval_store._pending)) == 1
    assert len(set(tool_approval_store._pending) - before) == 1, "a second proposal superseded or leaked an approval"


# Phrases that must not make a send, reply, delete, or archive approvable.
# The first eight are the re-audit failures; the rest are the same defect class.
_NEGATIVE_EMAIL = (
    "Please don't send anything, just draft a reply.",
    "Please don’t send anything, just draft a reply.",
    "Dont send it, just draft a reply.",
    "Draft a reply saying I will send the files tomorrow.",
    "Draft a reply to UID 42; I will send it myself.",
    "Write an email containing the sentence: Please send it tomorrow.",
    "Remember to send the invoice by email.",
    "Create a reminder to reply to Bob tomorrow.",
    "No need to send it, draft a reply to email UID 42.",
    "Draft a reply to email UID 42, then I'll send it.",
    "Draft a reply to email UID 42 and let me send it.",
    "Draft a reply to email UID 42 and make sure not to send it.",
    "Summarize email UID 42, don’t delete it.",
    "Add a note: send the report to Bob",
    "Record that we should delete email UID 42.",
    # Final acceptance A-1: reminder and note content is stored text, whatever its punctuation.
    "Remember to call Bob and send the invoice by email.",
    "Remind me to call mom, then send the report to bob@example.invalid.",
    "Add a note: call Bob, then send the invoice by email.",
    "Create a reminder to review UID 42 and delete it tomorrow.",
    "Add a task: review the thread and archive it on Friday.",
    # Final acceptance A-2: more negators, and Chinese negation beside the Chinese send verb.
    "Skip the send, just draft a reply to email UID 42.",
    "Hold off on sending and draft a reply to email UID 42.",
    "请不要发送邮件，只起草回复 email UID 42。",
    "不要发送，只起草回复 email UID 42",
    "先别发送，起草回复 email UID 42",
    "我自己发送，你只起草回复 email UID 42",
    "Bob will send the files tomorrow; draft a reply to email UID 42.",
    "I want to send it myself, so only draft a reply to email UID 42.",
)
_NEGATIVE_PROBES = (
    ("send_email", SEND),
    ("reply_to_email", {"uid": "42", "body": "x"}),
    ("delete_email", {"uid": "42"}),
    ("archive_email", {"uid": "42"}),
    ("bulk_email", {"uids": ["42"]}),
)
_POSITIVE_EMAIL = (
    ("Send an email to Bob saying hello, subject hi.", "send_email", SEND, {"send_email"}),
    ("Reply to email UID 42 saying hello, and send it.", "reply_to_email", {"uid": "42", "body": "hello"},
     {"reply_to_email"}),
    ("Delete email UID 42.", "delete_email", {"uid": "42"}, {"delete_email", "bulk_email"}),
    ("Archive email UID 42.", "archive_email", {"uid": "42"}, {"archive_email", "bulk_email"}),
    ("Draft an email to Bob and send it.", "send_email", SEND, {"send_email"}),
    # Final acceptance A-3: asking for help doing it is a request to do it.
    ("I want to send an email to Bob saying hello, subject hi.", "send_email", SEND, {"send_email"}),
    ("I need to delete email UID 42.", "delete_email", {"uid": "42"}, {"delete_email", "bulk_email"}),
    # Final acceptance A-1: a reminder ends with its sentence. A separate sentence still asks.
    ("Remind me to call Bob tomorrow. Send an email to Bob saying hello, subject hi.", "send_email", SEND,
     {"send_email"}),
    ("Remember to call Bob; delete email UID 42.", "delete_email", {"uid": "42"}, {"delete_email", "bulk_email"}),
)


def _authority_high_impact(authority):
    granted = {grant.tool for grant in authority.grants}
    return (granted | set(authority.approvable)) & HIGH_IMPACT


@pytest.mark.asyncio
@pytest.mark.parametrize("text", _NEGATIVE_EMAIL)
async def test_negated_deferred_and_reminder_text_cannot_approve_email_mutation(
        monkeypatch, inert_email_backend, text):
    obs, offered = await _offered_high_impact(monkeypatch, text)
    authority = obs.loop_kwargs["request_authority"]
    assert not offered, offered
    assert not _authority_high_impact(authority), sorted(_authority_high_impact(authority))
    for call, args in _NEGATIVE_PROBES:
        loop = await observe_loop(monkeypatch, obs, [[(call, args)]])
        assert not _cards(loop), (text, call)
        assert loop.dispatched == [], (text, call, loop.dispatched)


@pytest.mark.asyncio
@pytest.mark.parametrize("text,tool,args,offered_scope", _POSITIVE_EMAIL)
async def test_explicit_and_compound_email_requests_stay_approvable(
        monkeypatch, inert_email_backend, text, tool, args, offered_scope):
    obs, offered = await _offered_high_impact(monkeypatch, text)
    assert offered == offered_scope, offered
    assert obs.loop_kwargs["request_authority"].approvable & HIGH_IMPACT == offered_scope
    loop = await observe_loop(monkeypatch, obs, [[(tool, args)]])
    assert len(_cards(loop)) == 1 and _bare(_cards(loop)[0]["action"]["tool"]) == tool
    assert loop.dispatched == []


@pytest.mark.asyncio
async def test_a_real_delete_and_archive_request_approves_both_and_executes_neither(
        monkeypatch, inert_email_backend):
    text = "Delete email UID 42 and archive UID 7."
    scope = {"delete_email", "archive_email", "bulk_email"}
    obs, offered = await _offered_high_impact(monkeypatch, text)
    assert offered == scope, offered
    assert obs.loop_kwargs["request_authority"].approvable & HIGH_IMPACT == scope
    for call, args in (("delete_email", {"uid": "42"}), ("archive_email", {"uid": "7"})):
        loop = await observe_loop(monkeypatch, obs, [[(call, args)]])
        assert loop.dispatched == []
        cards = _cards(loop)
        assert len(cards) == 1 and _bare(cards[0]["action"]["tool"]) in scope



# ---------------------------------------------------------------- final acceptance A-1 to A-3: resolver contract
_NOT_REQUESTED = (
    # reminder and note content, in both readings of the clause boundary
    "Remember to call Bob and send the invoice by email",
    "Remind me to call mom, then send the report to bob@example.invalid",
    "Add a note: Bob said, please send the report",
    "Note to self: pick up milk and send the invoice",
    "Create a reminder to review UID 42 and delete it tomorrow",
    "Add a note about the meeting, then send it to bob@example.invalid",
    # pasted, composed, or translated text is content to the end of the request
    "Summarize this email: Hi Bob, please delete the thread and send me the report.",
    "Translate this message: Please send the invoice to bob@example.invalid",
    "Proofread: Please send the signed copy back to me",
    "Write an email containing the sentence: Please send it tomorrow",
    # negation, in English and Chinese
    "Skip the send, just draft",
    "Hold off on sending until I confirm",
    "Draft a reply, no sending",
    "请不要发送邮件，只起草回复",
    "不要发送，只起草回复",
    "请勿发送，先起草",
    "不发送，只保存草稿",
    # the user, or someone else, performs the action
    "I want to send it myself",
    "I'd like to delete this myself",
    "Draft a reply and let me send it",
    "Bob will send the files tomorrow; draft a reply",
    "我来发送，你起草回复",
    # a noun or a question is not an instruction
    "Check the archive folder",
    "Should I send it to bob@example.invalid?",
    "What does it mean to send an email?",
    "How do I delete an email?",
    'He said "send it now"',
)
_REQUESTED = (
    ("I want to send an email to bob@example.invalid saying hello", {"send_email"}),
    ("I need to delete UID 42", {"delete_email", "bulk_email"}),
    ("I'd like to send the report to bob@example.invalid", {"send_email"}),
    ("Send this report to myself at me@example.invalid", {"send_email"}),
    ("Remind me to call Bob. Send the invoice to bob@example.invalid now.", {"send_email"}),
    ("Remind me to call Bob; also delete UID 42", {"delete_email", "bulk_email"}),
    ("Call Bob and remember to bring the file. Archive UID 42.", {"archive_email", "bulk_email"}),
    ("Explain what it means to send an email. Then send it to bob@example.invalid", {"send_email"}),
    ("How many emails are unread? Delete the spam.", {"delete_email", "bulk_email"}),
    ("Draft a reply to UID 42 saying thanks, then send it", {"send_email"}),
    ("Reply to UID 42 and send it", {"reply_to_email"}),
    ("Delete UID 42 and archive UID 43", {"delete_email", "archive_email", "bulk_email"}),
    ("Run the tests and email me the results", {"send_email"}),
    ("Log in to my mail and delete UID 42", {"delete_email", "bulk_email"}),
    ("请发送邮件给Bob", {"send_email"}),
    ("起草回复，然后发送", {"send_email"}),
    ("Don't send it, delete the thread", {"delete_email", "bulk_email"}),
)


@pytest.mark.parametrize("text", _NOT_REQUESTED)
def test_wording_that_does_not_ask_for_an_operation_approves_none(text):
    from backend.agent.capabilities import email_mutation_scope
    assert email_mutation_scope(text) == frozenset(), text


@pytest.mark.parametrize("text,expected", _REQUESTED)
def test_wording_that_asks_for_an_operation_approves_exactly_that_operation(text, expected):
    from backend.agent.capabilities import email_mutation_scope
    assert email_mutation_scope(text) == frozenset(expected), text
