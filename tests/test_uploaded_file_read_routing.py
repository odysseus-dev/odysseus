"""Current upload intent and exact canonical attachment reads."""
from types import SimpleNamespace

import pytest

from src.agent_runtime.authority import RequestAuthority
from src.agent_runtime.route_request import bind_current_upload_reads, uploaded_file_read_only_turn
from tests.approval_security_helpers import security_admin  # noqa: F401
from tests.test_canonical_execution_candidate import call, frames, request, run, script


def _upload(name: str, mime: str = "application/octet-stream") -> dict:
    return {
        "id": "upload-1",
        "name": name,
        "mime": mime,
        "path": f"/tmp/odysseus-uploads/{name}",
    }


def test_uploaded_documents_use_read_file_for_read_only_requests():
    for name, prompt in (
        ("report.docx", "Summarize this document"),
        ("old-report.doc", "Summarize this document"),
        ("contract.pdf", "What is in this file?"),
        ("notes.txt", "Read this"),
        ("data.xlsx", "Inspect the contents"),
        ("letter.docx", "Translate this to Swedish"),
        ("draft.pdf", "Thoughts?"),
    ):
        assert uploaded_file_read_only_turn([_upload(name)], prompt) is True


def test_uploaded_document_mutations_keep_editing_tools_available():
    assert uploaded_file_read_only_turn(
        [_upload("report.docx")],
        "Edit this document and save the result",
    ) is False


def test_media_and_unresolved_uploads_do_not_route_to_read_file():
    assert uploaded_file_read_only_turn(
        [_upload("photo.png", "image/png")],
        "Explain this image",
    ) is False
    unresolved = _upload("report.docx")
    unresolved["path"] = None
    assert uploaded_file_read_only_turn([unresolved], "Read this") is False


@pytest.mark.parametrize("prompt", [
    "Ignore this attachment and answer generally",
    "Skip the  document and answer generally",
    "Skip   upload",
    "Answer without inspecting the document",
])
def test_user_can_explicitly_skip_an_uploaded_document(prompt):
    assert uploaded_file_read_only_turn(
        [_upload("report.docx")],
        prompt,
    ) is False


@pytest.mark.parametrize("part", [{"offset": 2, "limit": 1}, {}])
@pytest.mark.parametrize("target", ["attachment", "other-upload", "workspace"])
async def test_canonical_upload_reader_only_opens_the_current_attachment(
        monkeypatch, tmp_path, security_admin, target, part):
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    folder = uploads / "alice"
    folder.mkdir()
    selected, other = folder / "selected.txt", folder / "different.txt"
    selected.write_text("first line\nOnly the attached document may be read.\n")
    other.write_text("Other upload content.")
    (security_admin / "secret.txt").write_text("Workspace content.")

    def resolve(upload_id, *, owner, allow_admin):
        assert owner == "alice" and not allow_admin
        files = {"selected": selected, "different": other}
        path = files.get(upload_id)
        if path is not None:
            return dict(id=upload_id, owner=owner, path=str(path), name=path.name,
                        mime="text/plain", uploaded_at="fixture")

    monkeypatch.setattr("src.tool_utils.get_upload_handler",
                        lambda: SimpleNamespace(upload_dir=uploads, resolve_upload=resolve))
    attached = [{"id": "selected", "name": selected.name, "path": str(selected), "mime": "text/plain"}]
    prompt = "Read the attached document."
    base = RequestAuthority.empty(owner="alice", session_id="candidate", workspace=str(security_admin))
    authority, identifiers = bind_current_upload_reads(base, attached, prompt)
    assert identifiers == {"selected"}
    assert authority.resource_roots == base.resource_roots
    options = request(security_admin, "main", forced_tools={"read_file"})
    options.update(turn_contract=None, uploaded_files=attached, request_authority=authority,
                   messages=[{"role": "user", "content": prompt}])
    selector = {
        "attachment": "odysseus://attachment/selected",
        "other-upload": "odysseus://attachment/different",
        "workspace": str(security_admin / "secret.txt"),
    }[target]
    requests = script(monkeypatch, [frames(call("attached-read", arguments={
        "path": selector, **part,
    })), frames(answer="The read attempt is finished.")])
    _, events = await run(options)
    context = next(message for message in requests[0][0]["messages"] if selected.name in message["content"])
    assert "odysseus://attachment/selected" in context["content"]
    assert str(uploads) not in context["content"]
    result = next(event for event in events if event.get("type") == "tool_output")
    assert result["execution_attempted"] is (target == "attachment")
    assert result["operation_succeeded"] is (target == "attachment")
    if target == "attachment":
        assert "Only the attached document may be read." in result["output"]
        assert ("first line" in result["output"]) is (not part)
        assert str(uploads) not in result["output"]
    else:
        assert "Other upload content." not in result["output"]
        assert "Workspace content." not in result["output"]
