"""A reminder from Odysseus in the middle of a turn must not make Ajax forget its reasoning."""
from src.clean_agent_preview import provider_wire_messages


def render(messages):
    """The rule of Ajax's chat template (from Qwen 3.5): reasoning is kept only after the last real user message."""
    asked = max((i for i, m in enumerate(messages) if m['role'] == 'user' and not (
        m['content'].startswith('<tool_response>') and m['content'].endswith('</tool_response>'))), default=-1)
    return ''.join(
        f"[{m['role']}]{m.get('reasoning_content', '') if i > asked else ''}{m.get('content') or ''}\n"
        for i, m in enumerate(messages))


TURN = [
    {'role': 'user', 'content': 'Where can I find free metal music?'},
    {'role': 'assistant', 'content': None, 'reasoning_content': 'The first result is only sound effects.',
     'tool_calls': [{'id': 'a', 'type': 'function', 'function': {'name': 'web_search', 'arguments': '{}'}}]},
    {'role': 'tool', 'tool_call_id': 'a', 'content': 'Red Library: Metal'},
]
REMINDER = {'role': 'user', '_harness_control': True, 'content': 'Completion recovery: answer with source URLs.'}


def prompt(messages, model='Ajax-9B-GGUF'):
    return render(provider_wire_messages(messages, model))


def test_reminder_keeps_reasoning_and_the_prompt_read_so_far():
    after = prompt([*TURN, REMINDER])
    assert 'only sound effects' in after
    assert REMINDER['content'] in after
    assert after.startswith(prompt(TURN))


def test_new_user_message_still_ends_the_reasoning():
    question = {'role': 'user', 'content': 'And jazz?'}
    assert provider_wire_messages([*TURN, question], 'Ajax-9B-GGUF')[-1] == question
    assert 'only sound effects' not in prompt([*TURN, question])


def test_other_models_get_the_reminder_unchanged():
    for model in ('deepseek-chat', 'gpt-5', None):
        assert provider_wire_messages([REMINDER], model) == [{'role': 'user', 'content': REMINDER['content']}]
    assert REMINDER['_harness_control'] is True
