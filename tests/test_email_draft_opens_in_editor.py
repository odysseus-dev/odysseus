"""A draft written by the agent carries its document, so the page can open it."""
from types import SimpleNamespace

import pytest

from src.agent_runtime.canonical_engine import _build_tool_event
from src.agent_runtime.canonical_results import result_projection

DOCUMENT = "c7385f43-d8f6-4380-907d-cee366d237dd"


def draft(title="Friday lunch", **changes):
    text = (f"Created Odysseus email draft [{title}](#document-{DOCUMENT}) (document ID: {DOCUMENT}) from Work. "
            "It has not been sent; open the document in Odysseus to review and send.")
    return {"stdout": text, "stderr": "", "exit_code": 0, **changes}


def fields(tool, result):
    return result_projection(SimpleNamespace(tool_type=tool, content="{}"), result, "call")[1]


@pytest.mark.parametrize("tool", [
    "mcp__email__draft_email", "mcp__email__draft_email_reply", "mcp__email__ai_draft_email_reply", "draft_email",
])
def test_the_page_and_the_saved_message_get_the_document(tool):
    found = fields(tool, draft())
    assert found["doc_id"] == DOCUMENT
    assert found["document_action"] == "create"
    block = SimpleNamespace(tool_type=tool, content="{}")
    assert _build_tool_event(block, "", draft(), "", round_num=1, doc_id=found["doc_id"])["doc_id"] == DOCUMENT


def test_the_title_cannot_name_another_document():
    other = "00000000-0000-0000-0000-000000000000"
    assert fields("mcp__email__draft_email", draft(f"x (document ID: {other})"))["doc_id"] == DOCUMENT


@pytest.mark.parametrize("tool, result", [
    ("mcp__email__draft_email", draft(exit_code=1)),
    ("mcp__email__draft_email", draft(error="No email account is configured")),
    ("mcp__email__draft_email", {"stdout": "Created.", "exit_code": 0}),
    ("mcp__email__read_email", draft()),
    ("bash", draft()),
])
def test_nothing_else_opens_a_document(tool, result):
    assert "doc_id" not in fields(tool, result)
