"""Opening an email attachment in the editor only adds a document.

It must leave every other document alone, for the caller and for everyone else
on the instance, and the new document must belong to the caller.
"""

from contextlib import contextmanager
from email.message import EmailMessage
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient


ATTACHMENTS = {
    "notes.txt": (b"plain notes", "text", "plain"),
    "readme.md": (b"# Readme", "text", "markdown"),
    "forwarded.eml": (b"Subject: Inner\r\n\r\nInner body", "application", "octet-stream"),
    "report.docx": (b"docx bytes", "application", "octet-stream"),
    "scan.pdf": (b"%PDF-1.4 stand-in", "application", "pdf"),
}


def _message(filename):
    payload, maintype, subtype = ATTACHMENTS[filename]
    message = EmailMessage()
    message["Subject"] = "With attachment"
    message["Message-ID"] = "<source@example.com>"
    message.set_content("See attached")
    message.add_attachment(payload, maintype=maintype, subtype=subtype, filename=filename)
    return message.as_bytes()


@pytest.fixture
def mail(tmp_path, monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    import src.constants as constants
    import src.database as src_database
    import src.markitdown_runtime as markitdown_runtime
    from core import database
    from routes.document import document_helpers, document_routes
    from routes.email import email_helpers, email_routes

    monkeypatch.setenv("AUTH_ENABLED", "true")
    engine = create_engine(f"sqlite:///{tmp_path / 'documents.db'}")
    database.Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    for module in (database, src_database, document_routes, document_helpers):
        if hasattr(module, "SessionLocal"):
            monkeypatch.setattr(module, "SessionLocal", factory)

    with factory() as db:
        for owner in ("alice", "bob"):
            db.add(database.Session(
                id=f"{owner}-chat", name=owner, owner=owner,
                endpoint_url="http://127.0.0.1:1/v1", model="m",
            ))
            for n in range(2):
                db.add(database.Document(
                    id=f"{owner}-doc-{n}", session_id=f"{owner}-chat", owner=owner,
                    title=f"{owner} {n}", language="markdown", current_content="kept",
                ))
        db.commit()

    current = {"attachment": "notes.txt"}

    class Imap:
        def select(self, _folder, readonly=False):
            assert readonly
            return "OK", [b"1"]

    @contextmanager
    def imap(account_id=None, owner=""):
        yield Imap()

    monkeypatch.setattr(email_routes, "_start_poller", lambda: None)
    monkeypatch.setattr(email_routes, "_imap", imap)
    monkeypatch.setattr(
        email_routes, "_imap_uid_fetch",
        lambda conn, uid, query: ("OK", [(b"1 (UID 7)", _message(current["attachment"]))]),
    )
    monkeypatch.setattr(email_helpers, "ATTACHMENTS_DIR", tmp_path / "attachments")
    monkeypatch.setattr(constants, "UPLOAD_DIR", str(tmp_path / "uploads"))
    monkeypatch.setattr(markitdown_runtime, "convert_to_markdown", lambda _path: "docx text")
    monkeypatch.setattr("shutil.which", lambda _name: None)

    app = FastAPI()

    @app.middleware("http")
    async def as_user(request: Request, call_next):
        request.state.current_user = request.headers.get("x-test-user")
        request.state.api_token = False
        return await call_next(request)

    app.include_router(email_routes.setup_email_routes())
    app.include_router(document_routes.setup_document_routes(None, None))

    with TestClient(app) as client:
        def library(user):
            body = client.get("/api/documents/library", headers={"x-test-user": user}).json()
            return {row["id"] for row in body["documents"]}

        def open_attachment(user, filename):
            current["attachment"] = filename
            response = client.post(
                "/api/email/attachment-as-doc/7/0", headers={"x-test-user": user},
            )
            assert response.status_code == 200
            assert "doc_id" in response.json(), response.json()
            return response.json()["doc_id"]

        yield SimpleNamespace(
            client=client, library=library, open_attachment=open_attachment,
            factory=factory, database=database,
        )
    engine.dispose()


@pytest.mark.parametrize("filename", sorted(ATTACHMENTS))
def test_opening_an_attachment_keeps_every_existing_document(mail, filename):
    before = {user: mail.library(user) for user in ("alice", "bob")}
    assert before == {
        "alice": {"alice-doc-0", "alice-doc-1"},
        "bob": {"bob-doc-0", "bob-doc-1"},
    }

    created = mail.open_attachment("alice", filename)

    assert mail.library("alice") == before["alice"] | {created}
    assert mail.library("bob") == before["bob"]


def test_second_attachment_keeps_the_first(mail):
    first = mail.open_attachment("alice", "notes.txt")
    second = mail.open_attachment("alice", "readme.md")

    assert {first, second} <= mail.library("alice")


@pytest.mark.parametrize("filename, text", [("notes.txt", "plain notes"), ("scan.pdf", "scan")])
def test_attachment_document_opens_without_a_chat(mail, filename, text):
    created = mail.open_attachment("carol", filename)

    assert mail.library("carol") == {created}
    opened = mail.client.get(f"/api/document/{created}", headers={"x-test-user": "carol"})
    assert opened.status_code == 200
    assert text in opened.json()["current_content"]
    refused = mail.client.get(f"/api/document/{created}", headers={"x-test-user": "bob"})
    assert refused.status_code == 404


def test_attachment_document_keeps_its_source_email(mail):
    created = mail.open_attachment("alice", "notes.txt")

    with mail.factory() as db:
        row = db.get(mail.database.Document, created)
        assert (row.owner, row.source_email_uid, row.source_email_message_id) == (
            "alice", "7", "<source@example.com>",
        )
