from types import SimpleNamespace

import pytest

from backend.agent.compact_responses import (
    CompactResultDependencies,
    project_compact_result,
    project_compact_entity_result,
    project_note_locator,
)


def test_note_locator_preserves_lazy_empty_check_and_final_round_notice():
    trace = []
    def followup(*args, **kwargs):
        trace.append("locator")
        return "Read the located note now."
    def empty(output):
        trace.append("empty")
        return True
    plan = project_note_locator(
        "No candidates", "read note", "search", "listing", round_number=2, round_limit=3,
        search_recovery_attempted=False, locator_followup=followup, search_result_empty=empty,
    )
    assert plan.response == "" and len(plan.recovery_messages) == 2 and plan.search_recovery_attempted
    assert trace == ["locator", "empty"]
    trace.clear()
    plan = project_note_locator(
        "Located", "read note", "list", "listing", round_number=3, round_limit=3,
        search_recovery_attempted=True, locator_followup=followup, search_result_empty=empty,
    )
    assert plan.response == "I found a note, but could not read its content in this turn."
    assert plan.recovery_messages == () and trace == ["locator"]
    trace.clear()
    project_note_locator(
        "No candidates", "read note", "search", "listing", round_number=3, round_limit=3,
        search_recovery_attempted=True, locator_followup=followup, search_result_empty=empty,
    )
    assert trace == ["locator", "empty"]


def test_entity_projection_requires_confirmed_safe_ids_and_preserves_checklist_response():
    contract = SimpleNamespace(capabilities={"notes"}, required={"manage_notes"})
    args = {"action": "create", "checklist_items": []}
    result = {"note_id": "n-1"}
    projection = project_compact_entity_result(
        "manage_notes", args, result, "Saved", failed=False,
        proposal_count=1, turn_contract=contract,
    )
    assert projection.links == (("/#open=notes&note=n-1", "[Open note](/#open=notes&note=n-1)"),)
    assert projection.response == "Saved your checklist. [Open note](/#open=notes&note=n-1)"
    assert not projection.research_started
    result["note_id"] = "../untrusted"
    projection = project_compact_entity_result(
        "manage_notes", args, result, "Saved", failed=False,
        proposal_count=1, turn_contract=contract,
    )
    assert projection.links == () and projection.response is None


def test_calendar_projection_reconciles_deleted_uid_and_keeps_creation_confirmation():
    result = {"uid": "e-1", "anchor": "#event-e-1", "dtstart": "date", "response": "Created"}
    projection = project_compact_entity_result(
        "manage_calendar", {"action": "create-event"}, result, "Created",
        failed=False, proposal_count=1, turn_contract=None,
    )
    assert projection.calendar_confirmation == "Created"
    assert projection.links == (("#event-e-1", "[Open calendar event](#event-e-1)"),)
    projection = project_compact_entity_result(
        "manage_calendar", {"action": "delete", "uid": "e-1::calendar"}, result, "Deleted",
        failed=False, proposal_count=1, turn_contract=None,
    )
    assert projection.links == () and projection.removed_links == ("#event-e-1",)
    assert projection.calendar_confirmation is None


def test_research_projection_schedules_only_original_started_result_and_failed_results_have_no_links():
    result = {"research_session_id": "r1", "ui_event": "research_started"}
    projection = project_compact_entity_result(
        "trigger_research", {}, result, "Started research", failed=False,
        proposal_count=2, turn_contract=None,
    )
    assert projection.research_started and projection.response == "Started research"
    assert projection.links[0][0] == "#research-r1"
    projection = project_compact_entity_result(
        "trigger_research", {}, result, "Started research", failed=True,
        proposal_count=2, turn_contract=None,
    )
    assert not projection.research_started and projection.links == () and projection.response is None


def dependencies(**overrides):
    callbacks = {
        'canonical': lambda name: name.removeprefix('mcp__email__'),
        'documents': lambda *args, **kwargs: 'documents',
        'shell_listing': lambda *args, **kwargs: '',
        'direct_shell_request': lambda *args, **kwargs: False,
        'shell_output': lambda *args, **kwargs: 'stdout',
        'ui_panel': lambda *args, **kwargs: 'ui',
        'memory': lambda *args, **kwargs: 'memory',
        'tasks': lambda *args, **kwargs: 'tasks',
        'task_list_requires_synthesis': lambda *args, **kwargs: False,
        'skills': lambda *args, **kwargs: 'skills',
        'cookbook_servers': lambda *args, **kwargs: 'cookbook',
        'item_limit': lambda contract, default: default,
    }
    callbacks.update(overrides)
    return CompactResultDependencies(**callbacks)


def project(tool_type, *, args=None, result=None, output='', failed=False,
            proposal_count=1, latest_user='', dependencies_=None,
            required_artifacts=(), successful_artifact_write=False,
            previous_response='previous'):
    return project_compact_result(
        tool_type=tool_type, args=args or {}, result=result or {}, output=output,
        failed=failed, proposal_count=proposal_count, latest_user=latest_user,
        turn_contract=SimpleNamespace(), required_artifacts=required_artifacts,
        successful_artifact_write=successful_artifact_write,
        previous_response=previous_response,
        dependencies=dependencies_ or dependencies(),
    )


@pytest.mark.parametrize('kwargs', [
    {'tool_type': 'manage_documents', 'args': {'action': 'list'}, 'failed': True},
    {'tool_type': 'manage_documents', 'args': {'action': 'list'}, 'proposal_count': 2},
    {'tool_type': 'mcp__email__manage_documents', 'args': {'action': 'list'}},
    {'tool_type': None, 'args': {'action': 'list'}},
])
def test_inapplicable_or_failed_results_preserve_previous(kwargs):
    selected_tool = kwargs.pop('tool_type')
    assert project(selected_tool, **kwargs).response == 'previous'


def test_document_renderer_selection():
    assert project('manage_documents', args={'action': 'LIST'}).response == 'documents'


def test_ui_renderer_keeps_previous_when_renderer_has_no_response():
    deps = dependencies(ui_panel=lambda *args, **kwargs: '')
    assert project('ui_control', dependencies_=deps).response == 'previous'


def test_ui_renderer_output_replaces_previous():
    assert project('ui_control').response == 'ui'


def test_task_synthesis_returns_empty_response_and_signal():
    deps = dependencies(task_list_requires_synthesis=lambda _: True)
    projection = project('manage_tasks', args={'action': 'list'}, dependencies_=deps)
    assert projection.response == ''
    assert projection.needs_tool_free_synthesis is True


def test_artifact_shell_does_not_render_or_request_synthesis():
    deps = dependencies(shell_output=lambda *_: pytest.fail('must not render pending artifact'))
    projection = project(
        'bash', required_artifacts=('result.txt',), dependencies_=deps,
    )
    assert projection.response == 'previous'
    assert projection.needs_tool_free_synthesis is False


def test_empty_nonartifact_shell_requests_synthesis():
    projection = project('bash')
    assert projection.response == 'previous'
    assert projection.needs_tool_free_synthesis is True


def test_unavailable_email_response_applies_even_to_failed_result():
    projection = project(
        'mcp__email__list_emails', failed=True,
        result={'email_backend_unavailable': True},
    )
    assert 'currently unavailable' in projection.response


def test_injected_live_callback_is_used():
    calls = []
    deps = dependencies(documents=lambda raw, **kwargs: calls.append((raw, kwargs)) or 'live')
    projection = project('manage_documents', args={'action': 'list'}, result={'rows': 1}, dependencies_=deps)
    assert projection.response == 'live'
    assert calls == [({'rows': 1}, {'user_text': '', 'max_items': 8})]


def test_no_tool_or_multiple_calls_do_not_read_renderer_arguments():
    class UnreadableArguments(dict):
        def get(self, *args):
            pytest.fail('Inapplicable projections must not inspect arguments')
    for name, count in [(None, 1), ('manage_documents', 2), ('unknown_tool', 1)]:
        actual = project_compact_result(
            tool_type=name, args=UnreadableArguments(), result={}, output='', failed=False,
            proposal_count=count, latest_user='', turn_contract=SimpleNamespace(),
            required_artifacts=(), successful_artifact_write=False,
            previous_response='previous', dependencies=dependencies(),
        )
        assert actual.response == 'previous' and not actual.needs_tool_free_synthesis
