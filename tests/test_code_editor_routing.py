import pytest

from src.turn_contract import requested_capabilities, selected_tools_for_request, standalone_code_request


@pytest.mark.parametrize('text', [
    'write snake in python code', 'Build a calculator app',
    'Create a game in JavaScript', 'Make an SVG of a circle', 'just an svg',
    'Write a Python script to sort a list', 'Generate an HTML webpage',
])
def test_standalone_code_targets_editor(text):
    assert selected_tools_for_request(text) == {'create_document'}
    assert requested_capabilities(text) == {'documents'}


@pytest.mark.parametrize('text', [
    'Write snake.py in my repository', 'Create /tmp/snake.py in Python',
    'Build a game in this workspace', 'Make an SVG using Python',
    'Explain this Python code', 'Write an email about my game',
    'Create a task to write a Python script daily', 'Write a note about code',
    'Write a short example of Python code', 'Do not write any code',
    'Fix the code in this document',
])
def test_other_work_does_not_become_new_code_document(text):
    assert not standalone_code_request(text)
