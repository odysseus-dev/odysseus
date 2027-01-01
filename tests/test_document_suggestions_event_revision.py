"""The editor only accepts a suggestion that names the revision it was written for."""
import pytest

from backend.agent import compact_editor
from src import clean_agent_preview


@pytest.mark.parametrize("module", [clean_agent_preview, compact_editor])
def test_suggestions_event_names_the_reviewed_revision(module):
    revision = {"doc_id": "doc-1", "session_id": "chat-1", "version": 1, "digest": "abc"}
    result = {
        "doc_id": "doc-1",
        "suggestions": [{"id": "s1", "find": "a", "replace": "b", "reason": ""}],
        "reviewed_revision": revision,
    }

    assert module.document_suggestions_event(result)["reviewed_revision"] == revision

    del result["reviewed_revision"]
    assert "reviewed_revision" not in module.document_suggestions_event(result)
