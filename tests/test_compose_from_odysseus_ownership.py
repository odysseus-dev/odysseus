"""Only the user's own documents and pictures can be attached to a mail."""
import io
import zipfile

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import core.database as cdb
import src.auth_helpers as auth_helpers
from routes.email import email_helpers, email_routes
from routes.gallery import gallery_routes
from tests.helpers.database import disposable_database


@pytest.fixture
def staged(monkeypatch, tmp_path):
    """Attach one item as *owner*; returns (status, attached bytes)."""
    with disposable_database(tmp_path) as factory:
        monkeypatch.setattr(cdb, "SessionLocal", factory)
        uploads, pictures = tmp_path / "uploads", tmp_path / "pictures"
        uploads.mkdir()
        pictures.mkdir()
        monkeypatch.setattr(email_routes, "COMPOSE_UPLOADS_DIR", uploads)
        monkeypatch.setattr(gallery_routes, "_gallery_image_path", lambda name: pictures / name)
        with factory() as db:
            db.add(cdb.Session(id="bobs", name="b", endpoint_url="", model="m", owner="bob"))
            db.add(cdb.Session(id="alices", name="a", endpoint_url="", model="m", owner="alice"))
            for name, owner, session in (("own", "alice", None), ("foreign", "bob", None), ("orphan", None, None),
                                         ("bobs-chat", None, "bobs"), ("alices-chat", None, "alices")):
                db.add(cdb.Document(id=name, title=name, current_content=name, owner=owner, session_id=session))
                (pictures / f"{name}.png").write_text(name)
                if session is None:
                    db.add(cdb.GalleryImage(id=name, filename=f"{name}.png", prompt="", owner=owner))
            db.commit()

        def attach(owner, kind, item, zipped=False):
            app = FastAPI()
            app.include_router(email_routes.setup_email_routes())
            app.dependency_overrides[email_helpers.require_email_browser_session] = lambda: owner
            suffix, body = ("-zip", {"items": [{"kind": kind, "id": item}]}) if zipped else ("", {"kind": kind, "id": item})
            response = TestClient(app).post(f"/api/email/compose-from-odysseus{suffix}", json=body)
            if response.status_code != 200:
                return response.status_code, None
            content = (uploads / response.json()["token"]).read_bytes()
            if zipped:
                archive = zipfile.ZipFile(io.BytesIO(content))
                content = archive.read(archive.namelist()[0])
            return 200, content.decode()

        yield attach


@pytest.mark.parametrize("zipped", [False, True])
@pytest.mark.parametrize("kind, item, status", [
    ("document", "own", 200), ("document", "alices-chat", 200),
    ("document", "foreign", 404), ("document", "orphan", 404), ("document", "bobs-chat", 404),
    ("gallery", "own", 200), ("gallery", "foreign", 404), ("gallery", "orphan", 404),
])
def test_rows_of_others_and_of_nobody_stay_out(staged, kind, item, status, zipped):
    assert staged("alice", kind, item, zipped) == (status, item if status == 200 else None)


@pytest.mark.parametrize("kind", ["document", "gallery"])
def test_without_sign_in_the_one_user_can_attach_everything(staged, monkeypatch, kind):
    import routes.document.document_helpers as document_helpers
    import routes.gallery.gallery_helpers as gallery_helpers

    for module in (auth_helpers, document_helpers, gallery_helpers):
        monkeypatch.setattr(module, "_auth_disabled", lambda: True)
    assert staged("", kind, "orphan") == (200, "orphan")
    assert staged("", kind, "own") == (200, "own")
