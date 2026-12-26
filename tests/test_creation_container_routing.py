import pytest

from src.turn_contract import requested_capabilities, selected_tools_for_request


@pytest.mark.parametrize('prompt', [
    'create a task that research ai news every day 8 pm',
    'Create an automation to summarize my emails every morning',
    'Set up a recurring task to research weather at 8 pm',
    'can you make a task to research latest news in ai every day 8 pm',
    'Create a task to find current stock prices every morning',
    'Make a task to browse a toy store every Friday',
    'create task to do research once a day latest ai news',
    'Every Monday at 09:00 UTC research new battery technology for me.',
    'Each morning summarize my unread emails.',
    'Weekly, review my open tasks.',
    'Every day at 7pm check the weather.',
    'Create one task to summarize technology news every Monday, Wednesday and Friday at 09:15 UTC.',
    'Create a single task to research battery news each week.',
    'Make two tasks to check my email and research news every day.',
    'Set up 3 recurring automations to review documents.',
])
def test_automation_content_is_not_an_immediate_search_or_mail_action(prompt):
    assert selected_tools_for_request(prompt) == {'manage_tasks'}
    assert requested_capabilities(prompt) == {'tasks'}
    from src.turn_contract import broad_web_briefing_request
    assert not broad_web_briefing_request(prompt)


@pytest.mark.parametrize('prompt', [
    'create a todo, answer emails, write mom, whatsapp, pay bank',
    'Create a to-do list: research flights, check emails, pay bills',
    'Make a checklist for my tasks tomorrow',
])
def test_checklist_content_does_not_authorize_automation(prompt):
    assert selected_tools_for_request(prompt) == {'manage_notes'}
    assert requested_capabilities(prompt) == {'notes'}


@pytest.mark.parametrize('prompt', [
    'Explain why I should research battery technology every Monday.',
    'Translate to French: Every Monday research battery technology.',
    'Every Monday I research battery technology.',
    'Every Monday at 09:00 UTC add a calendar meeting.',
    'Make a note: Every Monday research battery technology.',
    'Research battery technology now.',
])
def test_described_or_quoted_cadence_is_not_scheduler_authority(prompt):
    from src.turn_contract import creation_container_tool
    assert creation_container_tool(prompt) is None


def test_task_creation_contract_keeps_required_scheduler_available():
    from src.tool_policy import ToolPolicy
    from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
    from src.turn_contract import resolve_turn_contract
    prompt = 'can you make a task to research latest news in ai every day 8 pm'
    selected = selected_tools_for_request(prompt)
    contract = resolve_turn_contract(
        capabilities=requested_capabilities(prompt), schemas=FUNCTION_TOOL_SCHEMAS,
        policy=ToolPolicy(), selected_tools=selected, required_tools=selected,
        message=prompt)
    assert not contract.unavailable
    assert 'manage_tasks' in contract.required
    assert 'web_search' not in contract.offered
