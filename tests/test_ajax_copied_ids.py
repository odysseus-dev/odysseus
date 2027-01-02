"""A record id copied with a wrong character still finds its record."""
import pytest

from src.clean_agent_preview import fit_copied_ids

SHOWN = "0f994960-5134-4cea-8cb7-9c44e3b9c871"
OTHER = "0ee39ad0-df34-4833-9d6a-10ef9767ad38"
HISTORY = [{"role": "tool", "content": f"- [{SHOWN}] **Recipes**\\n- [{OTHER}] **Hardware**"}]


def fitted(value, history=HISTORY, key="id"):
    args = {"action": "view", key: value}
    fit_copied_ids(args, history)
    return args[key]


@pytest.mark.parametrize("key", ["id", "note_id", "uid", "task_id", "memory_id"])
@pytest.mark.parametrize("copied", [
    "0f994960-5134-4cea-mcb7-9c44e3b9c871", "0f994960-5134-4cea-8cb7-9c44e3b9c87", "0f994960-5134-4cea-8cb7-9c44e3b9c8711",
])
def test_a_wrong_character_is_put_right(key, copied):
    assert fitted(copied, key=key) == SHOWN


@pytest.mark.parametrize("value", [
    SHOWN, "0f994960", "1f994960-5134-4cea-8cb7-9c44e3b9c871", "0f994960-aaaa-bbbb-cccc-dddddddddddd", "", "Recipes",
])
def test_other_values_are_left_alone(value):
    assert fitted(value) == value


def test_two_records_that_start_alike_are_not_guessed_between():
    twin = {"role": "tool", "content": SHOWN[:-1] + "2"}
    copied = SHOWN[:-1] + "3"
    assert fitted(copied, [*HISTORY, twin]) == copied


def test_an_id_the_chat_never_showed_is_left_alone():
    assert fitted(SHOWN[:-1] + "3", []) == SHOWN[:-1] + "3"
