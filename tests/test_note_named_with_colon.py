"""A note that the user names keeps its name as the title and the rest as its text."""
import pytest

from src.clean_agent_preview import normalize_preview_function_args

ASKED = "save a note called Cake: chocolate, 8 candles"


def noted(user_text=ASKED, **args):
    return normalize_preview_function_args("manage_notes", {"action": "add", **args}, user_text=user_text)[1]


@pytest.mark.parametrize("asked", [ASKED, 'Save a note titled "Cake": chocolate, 8 candles'])
def test_the_text_after_the_name_is_the_body(asked):
    args = noted(asked, title="Cake: chocolate, 8 candles")
    assert (args["title"], args["content"]) == ("Cake", "chocolate, 8 candles")


@pytest.mark.parametrize("asked, args", [
    ("make a note about Dune: Part Two", {"title": "Dune: Part Two"}),
    (ASKED, {"title": "Cake: chocolate, 8 candles", "content": "buy it on Friday"}),
    (ASKED, {"title": "Cake"}),
    (ASKED, {"title": "Cake: chocolate, 8 candles", "action": "update"}),
])
def test_any_other_title_stays(asked, args):
    assert noted(asked, **args) == {"action": "add", **args}
