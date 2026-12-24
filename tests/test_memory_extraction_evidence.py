"""Only what the user stated about themselves becomes a memory, in any language."""
import pytest

from services.memory.facts import says_something_personal, statement_behind, statement_containing


@pytest.mark.parametrize("message,quote,expected", [
    ("I live in Lisbon.", "I live in Lisbon", True),
    ("I live in Lisbon. Can you find cafes?", "I live in Lisbon", True),
    ("Can you tell me where I live?", "I live in Lisbon", False),
    ("I live in Lisbon?", "I live in Lisbon", False),
    ("Please read my records.", "My home is in Lisbon", False),
    ("I'm allergic to peanuts, so what can I cook?", "I'm allergic to peanuts", True),
    ("If I live in Lisbon, do I need a visa?", "I live in Lisbon", False),
    ("I speak English too.", "I speak English too", True),
    ("I'm vegetarian.", "I'm vegetarian", True),
    ("I got a new job at Contoso.", "I got a new job at Contoso", True),
    ("Always answer in Portuguese.", "Always answer in Portuguese", True),
    ("Moro no Porto e trabalho como analista.", "Moro no Porto", True),
    ("Ich wohne in Berlin.", "Ich wohne in Berlin", True),
    ("Je m'appelle Anne.", "Je m'appelle Anne", True),
    ("我住在上海。", "我住在上海", True),
    ("Onde fica o Porto?", "Onde fica o Porto", False),
    ("I am getting an error in line 5", "I am getting an error in line 5", False),
    ("I need a function that sorts a list", "I need a function that sorts a list", False),
    ("Show me my notes.", "Show me my notes", False),
])
def test_evidence_is_a_statement_of_the_user(message, quote, expected):
    assert bool(statement_containing(quote, [message])) is expected


def test_a_quote_that_was_never_said_is_no_evidence():
    assert statement_containing("I live in Lisbon", ["Thanks, that helps."]) is None
    assert statement_containing(None, ["I live in Lisbon."]) is None
    assert statement_containing("I", ["I live in Lisbon."]) is None


@pytest.mark.parametrize("message,expected", [
    ("My name is Alex and I work as a nurse.", True),
    ("Trabalho no hospital de Braga.", True),
    ("Fix the bug in parser.py and run the tests.", False),
    ("What is the capital of France?", False),
    ("", False),
])
def test_only_personal_messages_are_worth_a_model_call(message, expected):
    assert says_something_personal(message) is expected


@pytest.mark.parametrize("message,fact,expected", [
    ("I'm a nurse in Braga.", "User is a nurse in Braga", True),
    ("Ich bin Vegetarier und wohne in Berlin.", "User is vegetarian", True),
    ("I live in Porto now.", "User lives in Porto and works remotely", False),
    ("I live in Porto now.", "User lives in Lisbon", False),
    ("My daughter is 7.", "User has a daughter who is 6", False),
    ("What is the tallest mountain in Portugal?", "User lives in Portugal", False),
])
def test_a_paraphrase_has_to_come_from_a_statement(message, fact, expected):
    assert bool(statement_behind(fact, [message])) is expected
