import json
from types import SimpleNamespace

from backend.agent.compact_history import conversation


def test_web_heavy_followup_keeps_conversation_subject():
    def answer(question, text):
        trace = [
            {'role': 'assistant', 'tool_calls': [{'id': 'search', 'function': {'name': 'web_search', 'arguments': '{}'}}]},
            {'role': 'tool', 'tool_call_id': 'search', 'content': 'Search result. ' * 2500},
            {'role': 'assistant', 'content': text},
        ]
        return [
            {'role': 'user', 'content': question},
            {'role': 'assistant', 'content': text, 'metadata': {'clean_v3_turn': trace}},
        ]

    session = SimpleNamespace(history=(
        answer('Look up news Ethan and Hila', 'The H3 podcast has paused.')
        + answer('Tell me more', 'The H3 podcast crew made a statement.')
        + [{'role': 'user', 'content': 'What did the crew members say?'}]
    ))
    result = conversation(session, [{'role': 'user', 'content': 'What did the crew members say?'}])
    assert [m['content'] for m in result if m['role'] == 'user'] == [
        'Look up news Ethan and Hila', 'Tell me more', 'What did the crew members say?'
    ]
    assert any('H3 podcast crew' in m.get('content', '') for m in result)


def test_email_heavy_booking_flow_keeps_original_constraints():
    def turn(question, answer, tool_name='search_emails'):
        trace = [
            {'role': 'assistant', 'tool_calls': [{'id': 't', 'function': {'name': tool_name, 'arguments': '{}'}}]},
            {'role': 'tool', 'tool_call_id': 't', 'content': 'Email body. ' * 900},
            {'role': 'assistant', 'content': answer},
        ]
        return [
            {'role': 'user', 'content': question},
            {'role': 'assistant', 'content': answer, 'metadata': {'clean_v3_turn': trace}},
        ]

    history = []
    history += turn('I land 1 Dec and leave 17 Dec. Book a car.', 'Pickup 1 Dec, return 17 Dec.')
    for i in range(7):
        history += turn(f'follow up {i}', f'Follow up answer {i}.', 'search_emails')
    history.append({'role': 'user', 'content': 'What dates should you book?'})

    result = conversation(SimpleNamespace(history=history), [
        {'role': 'user', 'content': 'What dates should you book?'},
    ])

    users = [m['content'] for m in result if m['role'] == 'user']
    assert users[0] == 'I land 1 Dec and leave 17 Dec. Book a car.'
    assert any('Pickup 1 Dec, return 17 Dec.' in str(m.get('content') or '') for m in result)
    assert len(json.dumps(result)) < 60000
