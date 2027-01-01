"""When the wording did not announce a change, the agent may ask for it. It never runs without the answer."""
import json

import pytest

from backend.agent.approval_flow import propose_exact_operation
from backend.agent.capabilities import approval_eligible, cookbook_proposals
from src.agent_runtime.authority import ExactOperation, RequestAuthority, create_request_authority
from src.tool_capabilities import ToolRunSecurityContext
from tests.approval_security_helpers import security_admin  # noqa: F401


@pytest.fixture(autouse=True)
def _strict_authority_safeguard_enabled(monkeypatch):
    """Keep dev's strict per-request authority assertions under safeguard-on mode."""
    import src.tool_security as tool_security
    monkeypatch.setattr(tool_security, "_full_access_setting_enabled", lambda: False)

CASES = [
    ("Every morning at 8 send me a summary of my calendar", "manage_tasks",
     {"action": "create", "name": "Summary", "prompt": "Summarize my calendar", "schedule": "daily"}),
    ("Pause the morning summary", "manage_tasks", {"action": "pause", "task_id": "1"}),
    ("Turn what we did into a skill", "manage_skills", {"action": "add", "name": "x", "procedure": ["one"]}),
    ("Anna moved, her new address is anna@example.com", "manage_contact",
     {"action": "add", "name": "Anna", "email": "anna@example.com"}),
    ("Start Qwen on my GPU", "serve_model", {"repo_id": "Qwen/Qwen3-4B", "cmd": "vllm serve Qwen/Qwen3-4B"}),
    ("Download Qwen3 4B", "download_model", {"repo_id": "Qwen/Qwen3-4B"}),
    ("Stop the model server", "stop_served_model", {"session_id": "serve-1"}),
    ("Forget that I am vegetarian", "manage_memory", {"action": "delete", "memory_id": "1"}),
]


def _authority(request, **options):
    return create_request_authority(request, owner="alice", session_id="chat", canonical_catalog=True,
                                    **{"allow_manager_proposals": True, "execution_allowed": True, **options})


def _operation(tool, arguments):
    return ExactOperation.normalize(tool, json.dumps(arguments))


@pytest.mark.parametrize("request_text, tool, arguments", CASES)
def test_the_change_can_be_proposed_and_does_not_run_by_itself(security_admin, request_text, tool, arguments):
    authority = _authority(request_text)
    operation = _operation(tool, arguments)

    assert not authority.permits(operation)
    assert approval_eligible(authority, operation)


@pytest.mark.parametrize("request_text, tool, arguments", CASES)
def test_nobody_else_can_propose_it(security_admin, request_text, tool, arguments):
    operation = _operation(tool, arguments)
    authority = _authority(request_text)

    # An API token, a delegated run and a run without the page have nobody to ask.
    assert not approval_eligible(authority, operation, security=ToolRunSecurityContext(delegated_credential=True))
    child = authority.intersect(RequestAuthority.from_dict(authority.to_dict()))
    assert not approval_eligible(child, operation) and not child.permits(operation)


@pytest.mark.parametrize("request_text", [
    "Which tasks are scheduled? Do not change anything.",
    "Read-only: look at my skills and contacts.",
])
def test_a_read_only_request_proposes_nothing(security_admin, request_text):
    authority = _authority(request_text)

    for _, tool, arguments in CASES:
        operation = _operation(tool, arguments)
        assert not authority.permits(operation) and not approval_eligible(authority, operation)


def test_model_operations_are_listed_only_for_a_matching_verb():
    """They cost prompt space, so an ordinary message does not carry them."""
    assert cookbook_proposals("Start Qwen on my GPU") and cookbook_proposals("Can you download Qwen3 4B?")
    assert not cookbook_proposals("What is the weather in Porto?")
    assert not cookbook_proposals("Do not start or download anything")


def test_contacts_can_be_read_without_naming_a_person(security_admin):
    authority = _authority("Who are my contacts?")

    assert authority.permits(_operation("manage_contact", {"action": "list"}))
    assert not authority.permits(_operation("manage_contact", {"action": "delete", "uid": "1"}))


def test_the_card_shows_the_exact_change(security_admin):
    request_text, tool, arguments = CASES[0]
    authority = _authority(request_text)

    card = propose_exact_operation(operation=_operation(tool, arguments), authority=authority,
                                   security=ToolRunSecurityContext(run_id="run"), workspace=None)

    assert card["approval_id"]
    assert "manage_tasks" in json.dumps(card) and "Summarize my calendar" in json.dumps(card)


@pytest.mark.parametrize("request_text, tool, arguments", [
    *CASES[:7],
    ("Move the dentist to Friday", "manage_calendar", {"action": "update_event", "uid": "1", "summary": "Dentist"}),
    ("Tidy up my notes", "manage_contact", {"action": "add", "name": "Eve", "email": "eve@example.com"}),
    ("Tidy up my notes", "manage_tasks", {"action": "pause", "task_id": "1"}),
])
def test_yolo_does_not_run_what_was_only_proposed(security_admin, tmp_path, monkeypatch, request_text, tool, arguments):
    from src.agent_runtime import execution_policy

    monkeypatch.setattr(execution_policy, "_store_path", lambda: str(tmp_path / "policies.json"))
    yolo = execution_policy.set_policy("alice", "chat", "yolo", workspace=str(security_admin)).binding()
    asked, free = (_authority(request_text, workspace=str(security_admin), **extra) for extra in ({}, {"autonomy": yolo}))
    operation = _operation(tool, arguments)
    assert free.autonomy == yolo
    assert free.permits(operation) is asked.permits(operation)
    # Notes are bound to the exact record, so YOLO still covers them.
    note = _operation("manage_notes", {"action": "add", "title": "Milk"})
    assert free.permits(note)
