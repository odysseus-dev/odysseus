import pytest

from src.agent_runtime.owned_resources import ResourceIdentityError, _memory_record
from src.clean_agent_preview import compact_schemas, normalize_preview_call_args
from src.tool_capabilities import _action_from_content
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS


@pytest.mark.parametrize("word, action", [
    ("update", "edit"), ("remove", "delete"), ("forget", "delete"), ("remember", "add"),
    ("save", "add"), ("list", "list"), ("search", "search"),
])
def test_everyday_words_reach_the_right_memory_action(word, action):
    _, args = normalize_preview_call_args("manage_memory", {"action": word, "memory_id": "a1", "text": "Likes tea"})
    assert args["action"] == action
    assert _action_from_content("manage_memory", {"action": word}) == action


@pytest.mark.parametrize("field", ["id", "uid"])
def test_other_names_for_the_id_are_understood(field):
    _, args = normalize_preview_call_args("manage_memory", {"action": "delete", field: "2a3b4c5d"})
    assert args == {"action": "delete", "memory_id": "2a3b4c5d"}


def test_ajax_is_told_that_forgetting_deletes():
    schema = [s for s in FUNCTION_TOOL_SCHEMAS if s["function"]["name"] == "manage_memory"]
    description = compact_schemas(schema, model="Ajax")[0]["function"]["description"]
    assert "action=delete" in description and "action=add" in description


def test_unknown_memory_says_what_to_do(monkeypatch):
    class Store:
        def load(self, owner=None):
            return [{"id": "2a3b4c5d-6e7f", "owner": owner, "timestamp": 1, "text": "Likes tea"}]

    monkeypatch.setattr("src.ai_interaction._memory_manager", Store())
    for guess in ("zzz", "2"):
        with pytest.raises(ResourceIdentityError, match="action=list.*action=add"):
            _memory_record(guess, "sam", "t", prefix=True)
    assert _memory_record("2a3b4c5d", "sam", "t", prefix=True).record_id == "2a3b4c5d-6e7f"
