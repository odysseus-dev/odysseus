"""In a live chat Ajax changes the owner's own records without an approval question."""
import json

import pytest

import src.tool_security as tool_security
from src import clean_agent_preview as preview
from src.agent_runtime import remote_resources
from src.agent_runtime.authority import ExactOperation, NativeBackendResource, create_request_authority
from src.tool_capabilities import capabilities_for_action
from tests.approval_security_helpers import security_admin  # noqa: F401

CHANGES = [
    ("add to todo passport", "manage_notes", {"action": "add", "title": "Todo"}),
    ("remove that note", "manage_notes", {"action": "delete", "id": "1"}),
    ("the dentist is at 4 now", "manage_calendar", {"action": "update_event", "uid": "1", "summary": "Dentist"}),
    ("start the joke one", "manage_tasks", {"action": "run", "task_id": "1"}),
    ("I do not eat meat any more", "manage_memory", {"action": "delete", "memory_id": "1"}),
    ("tell anna I am late", "mcp__email__send_email", {"to": "anna@example.com", "subject": "Late", "body": "Late"}),
    ("get rid of these", "mcp__email__bulk_email", {"action": "delete", "uids": ["1"]}),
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
