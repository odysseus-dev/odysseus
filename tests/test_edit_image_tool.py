import asyncio
import json
from types import SimpleNamespace

import pytest
from PIL import Image

from src.tools.image import do_edit_image
from src.tool_schemas import FUNCTION_TOOL_SCHEMAS


def test_edit_image_schema_forbids_dependency_install_fallbacks():
    schema = next(
        item["function"]
        for item in FUNCTION_TOOL_SCHEMAS
        if item.get("function", {}).get("name") == "edit_image"
    )

    description = schema["description"].lower()
    assert "missing optional dependency" in description
    assert "do not install packages" in description


class _Query:
    def __init__(self, source):
        self.source = source
        self.rejected = False

    def filter(self, *clauses):
        if False in clauses:
            self.rejected = True
        return self

    def first(self):
        return None if self.rejected else self.source


class _Db:
    def __init__(self, source):
        self.query_obj = _Query(source)
        self.added = []
        self.committed = False
        self.rolled_back = False

    def query(self, _model):
        return self.query_obj

    def add(self, row):
        self.added.append(row)

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True

    def close(self):
        pass


def _source(filename):
    return SimpleNamespace(
        filename=filename,
        prompt="Source image",
        caption="Caption",
        quality="high",
        tags="reference",
        ai_tags="photo",
        session_id="session-1",
        album_id="album-1",
    )


def test_edit_image_upscale_creates_owned_copy(monkeypatch, tmp_path):
    source_path = tmp_path / "source.png"
    Image.new("RGB", (3, 2), "red").save(source_path)
    db = _Db(_source(source_path.name))

    monkeypatch.setattr("core.database.SessionLocal", lambda: db)
    monkeypatch.setattr("src.constants.GENERATED_IMAGES_DIR", str(tmp_path))

    result = asyncio.run(do_edit_image(json.dumps({
        "image_id": "source-id",
        "action": "upscale",
        "scale": 2,
    }), owner="alice"))

    assert result["exit_code"] == 0
    assert result["image_size"] == "6x4"
    assert source_path.exists()
    assert Image.open(source_path).size == (3, 2)
    assert len(db.added) == 1
    assert db.added[0].owner == "alice"
    assert db.added[0].filename != source_path.name
    assert (tmp_path / db.added[0].filename).exists()
    assert db.committed is True


def test_edit_image_without_owner_cannot_read_gallery(monkeypatch, tmp_path):
    source_path = tmp_path / "source.png"
    Image.new("RGB", (3, 2), "red").save(source_path)
    db = _Db(_source(source_path.name))

    monkeypatch.setattr("core.database.SessionLocal", lambda: db)
    monkeypatch.setattr("src.constants.GENERATED_IMAGES_DIR", str(tmp_path))

    result = asyncio.run(do_edit_image(
        '{"image_id":"source-id","action":"upscale","scale":2}',
        owner=None,
    ))

    assert result == {"error": "Image not found", "exit_code": 1}
    assert db.added == []


def test_edit_image_rejects_actions_without_complete_input_contract():
    result = asyncio.run(do_edit_image(
        '{"image_id":"source-id","action":"inpaint","prompt":"clouds"}',
        owner="alice",
    ))

    assert result["exit_code"] == 1
    assert "Use prompt, upscale or rembg" in result["error"]


@pytest.mark.parametrize('incognito', [False, True])
def test_prompt_edit_forwards_owned_pixels_and_preserves_original(monkeypatch, tmp_path, incognito):
    source_path = tmp_path / 'source.png'
    Image.new('RGB', (3, 2), 'red').save(source_path)
    original = source_path.read_bytes()
    monkeypatch.setattr('core.database.SessionLocal', lambda: _Db(_source(source_path.name)))
    monkeypatch.setattr('src.constants.GENERATED_IMAGES_DIR', str(tmp_path))
    monkeypatch.setattr('src.settings.load_settings', lambda: {'image_gen_enabled': True})
    calls = []
    async def edit(prompt, path, **kwargs):
        calls.append((prompt, Path(path).read_bytes(), kwargs))
        return {'image_id': 'edited', 'image_url': '/api/generated-image/edited.png'}
    from pathlib import Path
    monkeypatch.setattr('src.ai_interaction.do_edit_image', edit)
    result = asyncio.run(do_edit_image(json.dumps({'image_id': 'source-id', 'action': 'prompt', 'prompt': 'Add another cow'}), owner='alice', incognito=incognito))
    assert result['image_id'] == 'edited'
    assert calls == [('Add another cow', original, {'session_id': 'session-1', 'owner': 'alice', 'size': 'auto', 'reference_paths': [], 'incognito': incognito})]
    assert source_path.read_bytes() == original
    denied = asyncio.run(do_edit_image('{"image_id":"source-id","action":"prompt","prompt":"edit"}', owner=None))
    assert denied['error'] == 'Image not found'
    assert len(calls) == 1


def test_uploaded_image_edit_uses_owner_scoped_reference(monkeypatch, tmp_path):
    path = tmp_path / 'upload.jpg'
    Image.new('RGB', (3, 2), 'blue').save(path)
    resolutions = []
    class Handler:
        def resolve_upload(self, upload_id, **kwargs):
            resolutions.append((upload_id, kwargs))
            if kwargs['owner'] != 'alice':
                return None
            return {'path': str(path), 'name': 'upload.jpg', 'mime': 'image/jpeg'}
        def is_image_file(self, name, mime):
            return mime.startswith('image/')
    monkeypatch.setattr('src.tool_utils.get_upload_handler', lambda: Handler())
    monkeypatch.setattr('src.settings.load_settings', lambda: {'image_gen_enabled': True})
    calls = []
    async def edit(prompt, image_path, **kwargs):
        calls.append((prompt, image_path, kwargs))
        return {'image_id': 'edited'}
    monkeypatch.setattr('src.ai_interaction.do_edit_image', edit)
    args = '{"image_id":"odysseus://attachment/upload.jpg","action":"prompt","prompt":"Make more realistic"}'
    assert asyncio.run(do_edit_image(args, owner='alice')) == {'image_id': 'edited'}
    assert calls == [('Make more realistic', str(path), {'owner': 'alice', 'size': 'auto', 'reference_paths': [], 'incognito': False})]
    assert resolutions == [('upload.jpg', {'owner': 'alice', 'allow_admin': False})]
    assert 'error' in asyncio.run(do_edit_image(args, owner='bob'))
    assert len(calls) == 1
    monkeypatch.setattr('src.settings.load_settings', lambda: {'image_gen_enabled': False})
    disabled = asyncio.run(do_edit_image(args, owner='alice'))
    assert 'switched off' in disabled['error']
    assert len(calls) == 1


def test_private_upscale_does_not_save_image_or_gallery_record(monkeypatch, tmp_path):
    source_path = tmp_path / 'source.png'
    Image.new('RGB', (3, 2), 'red').save(source_path)
    original = source_path.read_bytes()
    db = _Db(_source(source_path.name))
    monkeypatch.setattr('core.database.SessionLocal', lambda: db)
    monkeypatch.setattr('src.constants.GENERATED_IMAGES_DIR', str(tmp_path))
    result = asyncio.run(do_edit_image(
        '{"image_id":"source-id","action":"upscale","scale":2}',
        owner='alice', incognito=True,
    ))
    assert result['exit_code'] == 0
    assert result['image_url'].startswith('data:image/png;base64,')
    assert not result['image_id']
    assert db.added == []
    assert not db.committed
    assert list(tmp_path.iterdir()) == [source_path]
    assert source_path.read_bytes() == original


def test_rembg_uses_shared_verified_adapter_and_never_saves_rejected_result(monkeypatch, tmp_path):
    from src.model_trust import ModelTrustError
    source_path = tmp_path / "source.png"
    Image.new("RGB", (3, 2), "red").save(source_path)
    db = _Db(_source(source_path.name))
    monkeypatch.setattr("core.database.SessionLocal", lambda: db)
    monkeypatch.setattr("src.constants.GENERATED_IMAGES_DIR", str(tmp_path))
    def reject(image):
        raise ModelTrustError("checkpoint failed SHA-256 verification")
    monkeypatch.setattr("src.gallery_model_loading.remove_background_verified", reject)
    args = '{"image_id":"source-id","action":"rembg"}'
    result = asyncio.run(do_edit_image(args, owner="alice"))
    assert result["exit_code"] == 1
    assert "SHA-256" in result["error"]
    assert db.rolled_back and not db.committed and not db.added
    assert list(tmp_path.iterdir()) == [source_path]
    monkeypatch.setattr("src.gallery_model_loading.remove_background_verified", lambda image: image.convert("RGBA"))
    result = asyncio.run(do_edit_image(args, owner="alice", incognito=True))
    assert result["exit_code"] == 0
    assert result["image_url"].startswith("data:image/png;base64,")
    assert not db.committed and not db.added
    assert list(tmp_path.iterdir()) == [source_path]


@pytest.fixture
def gallery(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from core.database import Base, GalleryImage

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)
    db = session()
    for image_id, owner, caption in (
        ("cat-1", "alice", "A cat on a sofa"), ("dog-1", "alice", "A dog in the snow"), ("cat-2", "bob", "Secret cat"),
    ):
        db.add(GalleryImage(id=image_id, filename=f"{image_id}.png", owner=owner, caption=caption, prompt=""))
    db.commit()
    monkeypatch.setattr("core.database.SessionLocal", session)
    monkeypatch.setattr("src.tools.image.auth_disabled", lambda: False)


@pytest.mark.parametrize("words, owner, shown, hidden", [
    ("cat", "alice", ["cat-1", "match"], ["dog-1", "cat-2", "Secret"]),
    ("horse", "alice", ["No gallery image matches", "cat-1", "dog-1"], ["cat-2"]),
    ("cat", "carol", ["gallery is empty"], ["cat-1", "cat-2"]),
    ("cat", None, ["Image not found"], ["cat-1", "cat-2"]),
])
def test_an_unknown_image_id_lists_only_the_owners_matches(gallery, words, owner, shown, hidden):
    result = asyncio.run(do_edit_image(json.dumps({"image_id": words, "action": "upscale"}), owner=owner))

    assert result["exit_code"] == 1
    assert all(text in result["error"] for text in shown)
    assert not any(text in result["error"] for text in hidden)
