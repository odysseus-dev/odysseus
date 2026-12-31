"""Canonical editor selection and exact revision at dispatch."""
from types import SimpleNamespace

import pytest

from core import database
from src import llm_core, tool_approvals
from src.agent_runtime.authority import OperationGrant, RequestAuthority
from tests.approval_security_helpers import security_admin, signed_chat_session
from tests.helpers.database import disposable_database
from tests.test_canonical_execution_candidate import call, frames, request, run


@pytest.fixture(autouse=True)
def _safeguards_enabled(monkeypatch):
    """Keep dev's prompt-injection gate and authority assertions under safeguard-on mode."""
    import src.settings as settings_mod
    import src.tool_security as tool_security
    orig_get_setting = settings_mod.get_setting
    monkeypatch.setattr(tool_security, "_full_access_setting_enabled", lambda: False)
    monkeypatch.setattr(
        settings_mod,
        "get_setting",
        lambda key, default=None: True if key == "external_untrusted_context_gate" else orig_get_setting(key, default),
    )


@pytest.mark.parametrize("tool", ["edit_document", "suggest_document"])
@pytest.mark.parametrize("stale", [False, True])
@pytest.mark.parametrize("requires_approval", [False, True])
async def test_active_editor_dispatch_uses_the_revision_shown_to_the_provider(
    monkeypatch, tmp_path, security_admin, stale, requires_approval, tool,
):
    options = request(security_admin, "main", forced_tools={tool})
    options.update(turn_contract=None, active_document=SimpleNamespace(id="selected"),
                   messages=[{"role": "user", "content": "Change the active document title line."}])
    if not requires_approval:
        options["history_session"] = signed_chat_session("alice", "candidate")
    store = tool_approvals.ToolApprovalStore()
    monkeypatch.setattr(tool_approvals, "tool_approval_store", store)
    options["request_authority"] = RequestAuthority(
        "editor-revision", "alice", "candidate", str(security_admin),
        grants=(OperationGrant(tool),),
    )
    seen = []
    with disposable_database(tmp_path) as factory:
        monkeypatch.setattr(database, "SessionLocal", factory)
        monkeypatch.setattr("src.database.SessionLocal", factory)
        with factory() as db:
            db.add(database.Session(id="candidate", name="Editor test", owner="alice",
                                    endpoint_url=options["endpoint_url"], model=options["model"]))
            db.add_all([
                database.Document(id="selected", session_id="candidate", owner="alice",
                                  title="Editor", current_content="Old title\nBody", version_count=1),
                database.Document(id="other", session_id="candidate", owner="alice",
                                  title="Other", current_content="Old title\nOther body", version_count=1),
            ])
            db.commit()

        def replace_editor_revision():
            with factory() as db:
                selected = db.get(database.Document, "selected")
                selected.version_count = 2
                selected.current_content = "Old title\nChanged by editor"
                db.commit()

        async def provider(**kwargs):
            seen.append(kwargs)
            if len(seen) == 1:
                assert any("Old title" in m["content"] for m in kwargs["messages"])
                if stale and not requires_approval:
                    replace_editor_revision()
                args = {"edits": [{"find": "Old title", "replace": "New title"}]} if tool == "edit_document" else {
                    "suggestions": [{"find": "Old title", "replace": "New title", "reason": "Clarity"}]}
                chunks = frames(call("editor-review", tool, args))
            else:
                chunks = frames(answer="The editor operation has finished.")
            for chunk in chunks:
                yield chunk

        monkeypatch.setattr(llm_core, "stream_llm", provider)
        chunks, events = await run(options)
        assert seen, chunks
        if requires_approval:
            card = next(event["data"] for event in events if event.get("type") == "ask_user")
            exact = store.consume(card["approval_id"], decision="approve_task", owner="alice", session_id="candidate")
            assert exact.pending.document_id == "selected"
            assert exact.pending.document_version == 1
            if stale:
                replace_editor_revision()
            _, events = await run(dict(options, exact_approval=exact))
            assert store.consume(card["approval_id"], decision="approve_task", owner="alice",
                                 session_id="candidate") is None

        result = next(event for event in events if event.get("type") == "tool_output")
        assert result["operation_succeeded"] is not stale
        assert result["execution_attempted"] is not stale
        with factory() as db:
            selected = db.get(database.Document, "selected")
            cards = [e for e in events if e.get("type") == "doc_suggestions"]
            if not stale and tool == "suggest_document":
                from src.tool_approvals import document_content_digest
                assert len(cards) == 1
                assert cards[0]["reviewed_revision"] == {"doc_id": "selected", "session_id": "candidate",
                                                        "version": 1, "digest": document_content_digest("Old title\nBody")}
                assert cards[0]["suggestions"][0]["replace"] == "New title"
                assert selected.current_content == "Old title\nBody" and selected.version_count == 1
                assert db.query(database.DocumentVersion).count() == 0
                return
            assert not cards
            assert selected.version_count == 2
            assert db.get(database.Document, "other").current_content == "Old title\nOther body"
            if stale:
                assert "changed" in result["output"]
                assert selected.current_content == "Old title\nChanged by editor"
                assert db.query(database.DocumentVersion).count() == 0
            else:
                assert selected.current_content == "New title\nBody"
                version = db.query(database.DocumentVersion).one()
                assert version.document_id == "selected"
                assert version.version_number == 2
                assert version.content == selected.current_content


async def test_editor_commit_rejects_a_coalesced_write_after_admission(monkeypatch, tmp_path):
    from src.agent_tools import document_tools

    with disposable_database(tmp_path) as factory:
        monkeypatch.setattr("src.database.SessionLocal", factory)
        with factory() as db:
            db.add(database.Document(id="selected", owner="alice", title="Editor",
                                     current_content="Old title\nBody", version_count=1))
            db.commit()
        update = document_tools.update_document_if_current

        def write_before_update(db, document, **proposed):
            with factory() as other_db:
                other = other_db.get(database.Document, "selected")
                other.current_content = "Old title\nChanged by editor"
                other_db.commit()
            return update(db, document, **proposed)

        monkeypatch.setattr(document_tools, "update_document_if_current", write_before_update)
        result = await document_tools.EditDocumentTool().execute(
            "<<<FIND>>>\nOld title\n<<<REPLACE>>>\nNew title\n<<<END>>>",
            {"owner": "alice", "doc_id": "selected", "expected_document_version": 1},
        )
        assert result["document_changed"] is True
        with factory() as db:
            document = db.get(database.Document, "selected")
            assert document.current_content == "Old title\nChanged by editor"
            assert document.version_count == 1
            assert db.query(database.DocumentVersion).count() == 0
