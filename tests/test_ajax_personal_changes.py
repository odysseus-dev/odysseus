"""In a live chat Ajax changes the owner's own records without an approval question."""
import json
from dataclasses import replace

import pytest

import src.tool_security as tool_security
from src import clean_agent_preview as preview
from src.agent_runtime import remote_resources
from src.agent_runtime.authority import (
    ExactOperation, NativeBackendResource, RequestAuthority, bind_request_authority, create_request_authority,
)
from src.tool_capabilities import ToolRunSecurityContext, capabilities_for_action
from tests.approval_security_helpers import security_admin  # noqa: F401

CHANGES = [
    ("add to todo passport", "manage_notes", {"action": "add", "title": "Todo"}),
    ("remove that note", "manage_notes", {"action": "delete", "id": "1"}),
    ("the dentist is at 4 now", "manage_calendar", {"action": "update_event", "uid": "1", "summary": "Dentist"}),
    ("start the joke one", "manage_tasks", {"action": "run", "task_id": "1"}),
    ("I do not eat meat any more", "manage_memory", {"action": "delete", "memory_id": "1"}),
    ("email anna@example.com saying I am late", "mcp__email__send_email",
     {"to": "anna@example.com", "subject": "Late", "body": "Late"}),
    ("delete the emails from Weekly Deals", "mcp__email__bulk_email", {"action": "delete", "uids": ["1"]}),
    ("anything new?", "mcp__email__search_emails", {"query": "new"}),
    ("anything new?", "mcp__email__draft_email", {"to": "anna@example.com", "subject": "Late", "body": "Late"}),
]
# The message does not order these mail changes, so the user answers first.
PROPOSALS = [
    ("tell anna I am late", "mcp__email__send_email", {"to": "anna@example.com", "subject": "Late", "body": "Late"}),
    ("get rid of these", "mcp__email__bulk_email", {"action": "delete", "uids": ["1"]}),
    *(("find the emails from Weekly Deals", "mcp__email__" + tool, arguments) for tool, arguments in (
        ("delete_email", {"uid": "1"}), ("archive_email", {"uid": "1"}), ("bulk_email", {"action": "junk", "uids": ["1"]}),
        ("reply_to_email", {"uid": "1", "body": "Late"}), ("block_sender", {"sender": "anna@example.com"}),
        ("unsubscribe_email", {"uid": "1"}), ("manage_email_state", {"action": "unblock_sender", "sender": "anna@example.com"}))),
]


@pytest.fixture(autouse=True)
def _full_access_off(monkeypatch):
    monkeypatch.setattr(tool_security, "_full_access_setting_enabled", lambda: False)
    # Stands in for a connected mail server.
    monkeypatch.setattr(remote_resources, "seal_backends",
                        lambda tools, **_options: tuple(NativeBackendResource(tool) for tool in tools))


def _authority(text, **options):
    return create_request_authority(
        text, owner="alice", session_id="chat", canonical_catalog=True, execution_allowed=True,
        allow_manager_proposals=True, live_owner_chat=True, **options)


@pytest.mark.parametrize("text, tool, arguments", CHANGES)
def test_a_personal_change_runs_in_the_chat_only(security_admin, text, tool, arguments):
    operation = ExactOperation.normalize(tool, json.dumps(arguments))
    authority = _authority(text, personal_changes=True)
    assert authority.permits(operation)
    plain = _authority(text)
    later = authority.continuation(owner="alice", session_id="chat")
    assert later.permits(operation) == plain.permits(operation)


@pytest.mark.parametrize("full_access", [False, True])
@pytest.mark.parametrize("text, tool, arguments", PROPOSALS)
def test_a_mail_change_the_user_did_not_order_is_only_proposed(
        security_admin, monkeypatch, text, tool, arguments, full_access):
    monkeypatch.setattr(tool_security, "_full_access_setting_enabled", lambda: full_access)
    operation = ExactOperation.normalize(tool, json.dumps(arguments))
    authority = _authority(text, personal_changes=True, allow_full_access=True)
    assert authority.full_access_granted is full_access
    assert not authority.permits(operation) and authority.permits_approval(operation)


@pytest.mark.parametrize("changed, text", [(False, "nothing was changed"), (True, "changes before it were made")])
def test_a_blocked_step_does_not_deny_what_was_done(changed, text):
    assert text in preview.denied_response(changed)


@pytest.mark.parametrize("tool, arguments", [
    ("mcp__email__bulk_email", {"action": "delete", "uids": ["1"]}), ("mcp__email__delete_email", {"uid": "1"}),
    ("mcp__email__archive_email", {"uid": "1"}), ("manage_notes", {"action": "add", "title": "Todo"}),
])
def test_a_finished_change_counts_as_one(tool, arguments):
    content = json.dumps(arguments)
    assert preview.execution_has_write_effect(
        tool, content, capabilities_for_action(tool, content), native_workspace_enabled=False)


@pytest.mark.parametrize("confirm, tool, to, twice", [
    (True, "mcp__email__draft_email", "Anna@example.com", True), (True, "mcp__email__send_email", "anna@example.com", True),
    (False, "mcp__email__send_email", "anna@example.com", False), (True, "mcp__email__draft_email", "leo@example.com", False),
    (True, "manage_notes", "anna@example.com", False),
])
def test_one_request_writes_one_email(monkeypatch, confirm, tool, to, twice):
    monkeypatch.setattr("src.settings.get_setting", lambda *_args, **_options: confirm)
    assert preview.email_written_twice(tool, {"to": to}, {"anna@example.com": "draft_email"}) is twice


def test_admin_and_shell_tools_are_not_personal(security_admin):
    authority, plain = (_authority("hello", personal_changes=flag) for flag in (True, False))
    for tool, arguments in (("manage_settings", {"action": "set", "key": "a", "value": "b"}),
                            ("manage_tokens", {"action": "create"}), ("host_shell", {"command": "id"})):
        operation = ExactOperation.normalize(tool, json.dumps(arguments))
        assert not plain.permits(operation) and not authority.permits(operation)


@pytest.mark.parametrize("owner, sign_in, tool, asks", [
    ("alice", False, "manage_notes", False), ("alice", False, "bash", False),
    ("bob", True, "manage_notes", False), ("bob", True, "bash", True),
])
@pytest.mark.parametrize("guard", [False, True])
def test_the_guard_setting_counts_without_an_admin_login(monkeypatch, owner, sign_in, tool, asks, guard):
    """Saved memories are outside text for the guard, so without this an ordinary request would ask."""
    monkeypatch.setattr(tool_security, "owner_is_admin_or_single_user", lambda _owner: not sign_in)
    monkeypatch.setattr("src.settings.get_setting", lambda key, default=None:
                        guard if key == "external_untrusted_context_gate" else default)
    chat = RequestAuthority("request", owner, "chat", "", personal_chat=True)
    security = ToolRunSecurityContext(external_untrusted_context_seen=True, inherited_sources=("web_search",))
    content = json.dumps({"action": "add", "title": "Todo"} if tool == "manage_notes" else {"command": "ls"})
    with bind_request_authority(chat):
        assert security.decision_for(tool, content).allowed is not (asks or guard)
    with bind_request_authority(replace(chat, inherited=True)):
        assert not security.decision_for(tool, content).allowed


@pytest.mark.parametrize("off, blocked, text", [
    ({"bash"}, {"bash"}, "ask an administrator"), ({"bash"}, set(), "#settings-tools--builtin-tools"),
    ({"web_search"}, set(), "turn on Web search"),
])
def test_ajax_is_told_which_tool_is_off_and_how_to_get_it(monkeypatch, off, blocked, text):
    from src.ajax_loop import _tools_off_note

    monkeypatch.setattr(tool_security, "blocked_tools_for_owner", lambda _owner: blocked)
    assert text in _tools_off_note(off, "bob")


@pytest.mark.parametrize("off, chunks, warned", [
    ({"web_search"}, [{"delta": "Python 3.13"}], True),
    ({"web_search"}, [{"delta": "Turn on Web search to check."}], False),
    ({"web_search"}, [{"type": "tool_start", "tool": "get_weather"}, {"delta": "Snow"}], False),
    ({"bash"}, [{"delta": "Done"}], False),
    (set(), [{"delta": "Hello"}], False),
])
async def test_an_answer_that_was_not_checked_says_so(off, chunks, warned):
    from src.ajax_loop import _say_when_not_checked, _tools_off_note

    async def stream():
        for chunk in chunks:
            yield "data: " + json.dumps(chunk) + "\n\n"
        yield "data: [DONE]\n\n"

    sent = [chunk async for chunk in _say_when_not_checked(stream(), _tools_off_note(off) if off else "")]
    assert sent[-1].startswith("data: [DONE]")
    assert any("may be out of date" in chunk for chunk in sent) is warned


def test_ajax_gets_the_question_when_the_picked_tool_is_off():
    from src import ajax_loop, clean_agent_preview
    from src.turn_contract import TurnContract, bind_turn_contract

    def contract(**fields):
        return TurnContract(**{**dict(
            capabilities=frozenset({"web"}), required=frozenset(), offered=frozenset({"manage_notes"}),
            executable=frozenset({"manage_notes"}), unavailable=frozenset({"web_search"}),
            schema_json=(json.dumps({"type": "function", "function": {"name": "manage_notes"}}),)), **fields})

    base = contract()
    with bind_turn_contract(None):
        got = ajax_loop._without_tools_that_are_off(base, {"web_search"})
        nothing_left = ajax_loop._without_tools_that_are_off(base, {"manage_notes"})
    assert not got.unavailable and got.offered == {"manage_notes"}
    assert not nothing_left.offered
    history = [{"role": "user", "content": "Who is the pope?"}]
    clean_agent_preview.add_clock(history, ajax_loop._tools_off_note({"web_search"}))
    assert "web search is off" in history[0]["content"] and history[1]["content"] == "Who is the pope?"


def test_a_switched_off_browser_links_to_its_switch(monkeypatch):
    from src import settings
    from src.ajax_loop import _tools_off_note

    monkeypatch.setattr(tool_security, "blocked_tools_for_owner", lambda _owner: set())
    monkeypatch.setattr(settings, "get_setting", lambda key, default=None: ["private_browser"])
    note = _tools_off_note({"private_browser", "web_fetch"}, "alice")
    assert note.startswith("the private browser is off") and "(#settings-tools--builtin-tools)" in note


@pytest.fixture
def signed_in_member(monkeypatch):
    from src.agent_runtime import authority
    monkeypatch.setattr(authority, "owner_is_admin_or_single_user", lambda owner: False)
    monkeypatch.setattr(tool_security, "owner_is_admin_or_single_user", lambda owner: False)
    monkeypatch.setattr(tool_security, "_is_existing_account", lambda owner: True)


def test_a_member_reads_a_link_without_an_approval_question(signed_in_member):
    page = ExactOperation.normalize("web_fetch", json.dumps({"url": "https://example.com/a"}))
    authority = _authority("summarise https://example.com/a in two sentences", personal_changes=True)
    assert authority.permits(page) and not authority.permits_approval(page)


def test_only_an_administrator_is_offered_the_browser(signed_in_member):
    page = ExactOperation.normalize("private_browser", json.dumps({"action": "open", "url": "https://example.com"}))
    authority = _authority("open example.com in the browser", personal_changes=True)
    assert not authority.permits(page) and not authority.permits_approval(page)
