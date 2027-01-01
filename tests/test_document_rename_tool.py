"""Ajax can change the title of the open document."""
import asyncio
import uuid

import pytest

from src.agent_tools.document_tools import (
    EditDocumentTool, UpdateDocumentTool, set_active_document, split_title_block,
)
from src.database import Document, DocumentVersion, SessionLocal
from src.tool_schemas import function_call_to_tool_block


@pytest.fixture
def document():
    doc_id = str(uuid.uuid4())
    with SessionLocal() as db:
        db.add(Document(id=doc_id, title="Tea", language="text", current_content="Tea is a drink.",
                        version_count=1, owner="alice", is_active=True))
        db.commit()
    yield doc_id
    set_active_document(None)
    with SessionLocal() as db:
        db.query(DocumentVersion).filter(DocumentVersion.document_id == doc_id).delete()
        db.query(Document).filter(Document.id == doc_id).delete()
        db.commit()


@pytest.mark.parametrize(("tool", "args", "content"), [
    ("edit_document", {"title": "Green Tea"}, "Tea is a drink."),
    ("edit_document", {"title": "Green Tea", "edits": [{"find": "Tea is", "replace": "Tea is"}]}, "Tea is a drink."),
    ("edit_document", {"title": "Green Tea", "edits": [{"find": "a drink", "replace": "a leaf"}]}, "Tea is a leaf."),
    ("update_document", {"title": "Green Tea", "content": ""}, "Tea is a drink."),
    ("update_document", {"title": "Green Tea", "content": "Tea is a drink."}, "Tea is a drink."),
    ("update_document", {"title": "Green Tea", "content": "All new."}, "All new."),
])
def test_rename(document, tool, args, content):
    import json
    block = function_call_to_tool_block(tool, json.dumps(args))
    handler = {"edit_document": EditDocumentTool, "update_document": UpdateDocumentTool}[tool]()
    result = asyncio.run(handler.execute(block.content, {"doc_id": document, "owner": "alice"}))
    assert not result.get("error"), result
    assert result["title"] == "Green Tea"
    with SessionLocal() as db:
        saved = db.get(Document, document)
        assert (saved.title, saved.current_content, saved.version_count) == ("Green Tea", content, 2)


def test_another_account_cannot_rename_it(document):
    result = asyncio.run(EditDocumentTool().execute(
        "<<<TITLE>>>\nMine\n<<<END>>>", {"doc_id": document, "owner": "bob"}))
    assert result["error"]
    with SessionLocal() as db:
        assert db.get(Document, document).title == "Tea"


def test_a_title_marker_inside_the_text_stays_text():
    text = "How it works: <<<TITLE>>>\nx\n<<<END>>>"
    assert split_title_block(text) == (None, text)
