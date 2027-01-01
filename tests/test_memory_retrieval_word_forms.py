"""Without a vector index, memories are found by their words, in any form and language."""
import pytest

from src.chat_processor import ChatProcessor

MEMORIES = ["User has two cats, Tom and Mia", "User's GPU is an RTX 5090", "User is writing a thesis on coral reefs",
            "Utilizador trabalha em Braga", "用户住在上海", "User has a mortgage with Contoso Bank"]


def _find(message):
    entries = [{"id": str(number), "text": text, "timestamp": 0} for number, text in enumerate(MEMORIES)]
    return [entry["text"] for entry in ChatProcessor(None, None)._hybrid_retrieve(message, entries)]


@pytest.mark.parametrize("message,expected", [
    ("My cat is not eating, what can I do?", 0),
    ("Which model fits my GPUs?", 1),
    ("Outline the second chapter of my theses", 2),
    ("Onde trabalho?", 3),
    ("上海天气怎么样", 4),
    ("Compare mortgages for me", 5),
])
def test_another_form_of_the_word_finds_the_memory(message, expected):
    assert _find(message) == [MEMORIES[expected]]


@pytest.mark.parametrize("message", ["What is 2+2?", "Explain how photosynthesis works", ""])
def test_an_unrelated_message_gets_no_memory(message):
    assert _find(message) == []
