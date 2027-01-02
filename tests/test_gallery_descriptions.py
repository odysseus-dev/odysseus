"""Gallery photo descriptions: model choice, provider formats, and the routes."""
import asyncio
import base64
import io
import json
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

import core.database as cdb
import routes.gallery.gallery_describe as describe
import routes.gallery.gallery_routes as gallery_routes
import src.chat_helpers as chat_helpers
import src.document_processor as document_processor
import src.endpoint_resolver as endpoint_resolver
import src.llm_core as llm_core
import src.model_policy as model_policy
from core.database import GalleryImage

MAIN = ("http://main.example/v1", "main-vl", {})
SPARE = ("http://spare.example/v1", "spare-vl", {})


def _png(size=(8, 8)):
    out = io.BytesIO()
    Image.new("RGB", size, "red").save(out, format="PNG")
    return out.getvalue()


@pytest.fixture
def photo(tmp_path):
    path = tmp_path / "photo.png"
    path.write_bytes(_png())
    return path


@pytest.fixture
def models(monkeypatch):
    """The Vision setting resolves to MAIN, with SPARE as its fallback."""
    settings = {"vision_enabled": True, "vision_model": "main-vl"}

    def resolve(name, owner=None):
        routes = {"main-vl": MAIN, "spare-vl": SPARE, "text-only": ("http://main.example/v1", "text-only", {})}
        if name not in routes:
            raise ValueError("not found")
        return routes[name]

    monkeypatch.setattr(document_processor, "_load_vl_settings", lambda: settings)
    monkeypatch.setattr(document_processor, "_resolve_vl_model", resolve)
    monkeypatch.setattr(endpoint_resolver, "resolve_vision_fallback_candidates", lambda owner=None: [SPARE])
    monkeypatch.setattr(chat_helpers, "model_supports_vision", lambda name, url="", owner=None: "vl" in name)
    monkeypatch.setattr(model_policy, "allowed_models_for_owner", lambda owner, **k: None)
    return settings


@pytest.fixture
def answers(monkeypatch):
    """Replies by model name. An exception is raised instead of returned."""
    replies, calls = {}, []

    async def call(url, model, messages, **kwargs):
        calls.append({"model": model, "messages": messages, **kwargs})
        reply = replies.get(model, "")
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(llm_core, "llm_call_async", call)
    return replies, calls


def test_the_settings_model_comes_first_and_then_its_fallbacks(models):
    assert describe.resolve_models("", "alice") == [MAIN, SPARE]


def test_a_chosen_model_is_used_alone(models):
    assert describe.resolve_models("spare-vl", "alice") == [SPARE]


def test_the_fallbacks_work_without_a_settings_model(models):
    models["vision_model"] = "missing"
    assert describe.resolve_models("", "alice") == [SPARE]


@pytest.mark.parametrize("model,allowed,error", [
    ("text-only", None, describe.NotAVisionModel),
    ("missing", None, describe.ModelNotFound),
    ("main-vl", frozenset({"spare-vl"}), describe.ModelNotFound),
])
def test_an_unusable_choice_is_refused(models, monkeypatch, model, allowed, error):
    monkeypatch.setattr(model_policy, "allowed_models_for_owner", lambda owner, **k: allowed)
    with pytest.raises(error):
        describe.resolve_models(model, "alice")


def test_nothing_runs_with_vision_turned_off(models, answers, photo):
    models["vision_enabled"] = False
    with pytest.raises(describe.VisionDisabled):
        asyncio.run(describe.describe_image(photo, "alice"))
    assert answers[1] == []


@pytest.mark.parametrize("first", [RuntimeError("down"), "", "<think>still thinking</think>"])
def test_the_fallback_answers_when_the_first_model_does_not(models, answers, photo, first):
    answers[0].update({"main-vl": first, "spare-vl": "A red square."})
    assert asyncio.run(describe.describe_image(photo, "alice")) == ("A red square.", "spare-vl")


def test_the_error_says_whether_the_model_failed_or_gave_nothing(models, answers, photo):
    answers[0].update({"main-vl": RuntimeError("secret"), "spare-vl": RuntimeError("secret")})
    with pytest.raises(describe.DescribeError) as failed:
        asyncio.run(describe.describe_image(photo, "alice"))
    assert type(failed.value) is describe.DescribeError
    answers[0].update({"spare-vl": ""})
    with pytest.raises(describe.EmptyAnswer):
        asyncio.run(describe.describe_image(photo, "alice"))


@pytest.mark.parametrize("name", ["clip.mp4", "scan.tiff", "noextension"])
def test_other_files_are_refused_before_a_model_is_asked(models, answers, tmp_path, name):
    path = tmp_path / name
    path.write_bytes(b"x")
    with pytest.raises(describe.UnsupportedImage):
        asyncio.run(describe.describe_image(path, "alice"))
    assert answers[1] == []


def test_finding_a_model_does_not_block_other_requests(models, answers, photo, monkeypatch):
    def slow(name, owner=None):
        time.sleep(0.3)
        return MAIN

    monkeypatch.setattr(document_processor, "_resolve_vl_model", slow)
    answers[0]["main-vl"] = "A red square."

    async def main():
        ticks = 0
        task = asyncio.create_task(describe.describe_image(photo, "alice"))
        while not task.done():
            ticks += 1
            await asyncio.sleep(0.01)
        return ticks

    assert asyncio.run(main()) >= 10


@pytest.mark.parametrize("url,model,provider", [
    ("http://localhost:8080/v1", "qwen2.5-vl", "openai"),
    ("http://localhost:11434", "gemma3:27b", "ollama"),
    ("https://api.anthropic.com/v1", "claude-sonnet-4-5", "anthropic"),
    ("https://chatgpt.com/backend-api/codex", "gpt-5", "chatgpt-subscription"),
])
def test_each_provider_gets_the_photo_and_a_redo_asks_again(photo, monkeypatch, url, model, provider):
    sent = []
    text = "A red square."
    reply = {
        "openai": {"choices": [{"message": {"content": text}}]},
        "ollama": {"message": {"role": "assistant", "content": text}, "done": True},
        "anthropic": {"content": [{"type": "text", "text": text}]},
    }.get(provider)

    class Response:
        status_code, is_success, text = 200, True, json.dumps(reply)

        def json(self):
            return reply

    async def post(client, url, headers, json=None, timeout=None):
        sent.append(json)
        return Response()

    async def stream(url, model, messages, **kwargs):
        sent.append({"messages": messages})
        yield 'data: {"delta": "%s"}\n\n' % text
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(llm_core, "httpx_post_kimi_aware_async", post)
    monkeypatch.setattr(llm_core, "stream_llm", stream)
    monkeypatch.setattr(llm_core, "_is_managed_stream_endpoint", lambda url: False)
    monkeypatch.setattr(llm_core, "_response_cache", {})
    monkeypatch.setattr(describe, "resolve_models", lambda model_, owner: [(url, model, {})])
    assert llm_core._detect_provider(url) == provider

    assert asyncio.run(describe.describe_image(photo, "alice")) == (text, model)
    message = sent[0]["messages"][0]
    if provider == "ollama":
        image = message["images"][0]
    elif provider == "anthropic":
        image = next(b["source"]["data"] for b in message["content"] if b["type"] == "image")
    else:
        image = next(b["image_url"]["url"] for b in message["content"] if b["type"] == "image_url").split(",", 1)[1]
    assert Image.open(io.BytesIO(base64.b64decode(image))).size == (8, 8)

    asyncio.run(describe.describe_image(photo, "alice", again=True))
    assert len(sent) == 2, "the redo was answered from the cache"


@pytest.fixture
def gallery(monkeypatch, tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'g.db'}",
                           connect_args={"check_same_thread": False}, poolclass=NullPool)
    cdb.Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    monkeypatch.setattr(gallery_routes, "SessionLocal", Session)
    monkeypatch.setattr(gallery_routes, "get_current_user", lambda request: "alice")
    monkeypatch.setattr(gallery_routes, "_gallery_image_path", lambda name: tmp_path / name)
    with Session() as db:
        for image_id, suffix, owner, caption in (
            ("new", "png", "alice", ""), ("done", "png", "alice", "A cat."),
            ("video", "mp4", "alice", ""), ("bobs", "png", "bob", "A dog."),
        ):
            (tmp_path / f"{image_id}.{suffix}").write_bytes(_png())
            db.add(GalleryImage(id=image_id, filename=f"{image_id}.{suffix}", prompt="", model="", tags="",
                                ai_tags="", caption=caption, owner=owner, is_active=True, file_size=12))
        db.commit()
    app = FastAPI()
    app.include_router(gallery_routes.setup_gallery_routes())
    client = TestClient(app)

    def caption(image_id, value=None):
        with Session() as db:
            row = db.get(GalleryImage, image_id)
            if value is not None:
                row.caption = value
                db.commit()
            return row.caption

    client.caption = caption
    return client


def test_a_description_is_saved_and_kept_until_a_redo(gallery, models, answers):
    answers[0]["main-vl"] = "A red square."
    assert gallery.post("/api/gallery/new/describe").json() == {
        "ok": True, "caption": "A red square.", "model": "main-vl"}
    assert gallery.caption("new") == "A red square."

    assert gallery.post("/api/gallery/done/describe").json()["skipped"] is True
    assert gallery.caption("done") == "A cat."
    gallery.post("/api/gallery/done/describe?force=1&model=main-vl")
    assert gallery.caption("done") == "A red square."


def test_a_caption_written_while_the_model_works_is_kept(gallery, monkeypatch):
    async def slow(*args, **kwargs):
        gallery.caption("new", "My own words.")
        return "A red square.", "main-vl"

    monkeypatch.setattr(gallery_routes, "describe_image", slow)
    assert gallery.post("/api/gallery/new/describe").json()["caption"] == "My own words."
    assert gallery.caption("new") == "My own words."


def test_someone_elses_photo_is_not_found(gallery, models, answers):
    assert gallery.post("/api/gallery/bobs/describe?force=1").status_code == 404
    assert answers[1] == [] and gallery.caption("bobs") == "A dog."


def test_errors_never_carry_exception_text(gallery, models, answers, monkeypatch):
    answers[0].update({"main-vl": RuntimeError("secret"), "spare-vl": RuntimeError("secret")})
    assert gallery.post("/api/gallery/new/describe").json() == {
        "ok": False, "error": "Vision model request failed"}

    async def broken(*args, **kwargs):
        raise OSError("secret")

    monkeypatch.setattr(gallery_routes, "describe_image", broken)
    assert "secret" not in gallery.post("/api/gallery/new/describe").text


def test_the_batch_lists_only_photos_that_need_a_description(gallery, models):
    data = gallery.post("/api/gallery/describe-batch").json()
    assert data["image_ids"] == ["new"] and data["total_pending"] == 1


def test_the_batch_reports_a_bad_model_before_the_run(gallery, models):
    data = gallery.post("/api/gallery/describe-batch?model=text-only").json()
    assert data == {"ok": False, "error": describe.NotAVisionModel.message}


@pytest.mark.parametrize("url,cost", [("http://localhost:11434", 0.0), ("https://unknown.example/v1", None)])
def test_the_batch_price_is_zero_for_local_models_and_empty_when_unknown(gallery, monkeypatch, url, cost):
    monkeypatch.setattr(describe, "resolve_models", lambda model, owner: [(url, "some-unpriced-vl", {})])
    assert gallery.post("/api/gallery/describe-batch").json()["estimated_cost_usd"] == cost


def test_clearing_leaves_other_users_alone(gallery):
    assert gallery.post("/api/gallery/clear-captions").json() == {"ok": True, "cleared": 1}
    assert gallery.caption("done") == "" and gallery.caption("bobs") == "A dog."


def test_the_library_counts_described_photos(gallery):
    data = gallery.get("/api/gallery/library").json()
    assert (data["total"], data["total_described"]) == (3, 1)


def test_model_supports_vision_receives_owner(models, monkeypatch):
    seen = []

    def check(name, url="", owner=None):
        seen.append((name, url, owner))
        return "vl" in name

    monkeypatch.setattr(chat_helpers, "model_supports_vision", check)
    assert describe.resolve_models("spare-vl", "alice") == [SPARE]
    assert seen == [("spare-vl", SPARE[0], "alice")]


def test_default_and_fallback_models_respect_owner_allowlist_and_dedupe(models, monkeypatch):
    monkeypatch.setattr(endpoint_resolver, "resolve_vision_fallback_candidates", lambda owner=None: [MAIN, SPARE])
    assert describe.resolve_models("", "alice") == [MAIN, SPARE]

    monkeypatch.setattr(model_policy, "allowed_models_for_owner", lambda owner, **k: frozenset({"spare-vl"}))
    assert describe.resolve_models("", "alice") == [SPARE]

    monkeypatch.setattr(model_policy, "allowed_models_for_owner", lambda owner, **k: frozenset())
    with pytest.raises(describe.NoVisionModel):
        describe.resolve_models("", "alice")


def test_corrupt_image_bytes_are_refused_before_calling_vision_model(models, answers, tmp_path):
    bad = tmp_path / "broken.png"
    bad.write_bytes(b"not a real png image")
    with pytest.raises(describe.UnsupportedImage):
        asyncio.run(describe.describe_image(bad, "alice"))
    assert answers[1] == []


def test_soft_deleted_photo_is_not_found_by_describe(gallery, models, answers):
    db = gallery_routes.SessionLocal()
    try:
        img = db.query(GalleryImage).filter(GalleryImage.id == "new").first()
        img.is_active = False
        db.commit()
    finally:
        db.close()
    assert gallery.post("/api/gallery/new/describe").status_code == 404
    assert answers[1] == []


def test_missing_image_file_raises_file_not_found_not_unsupported_image(models, answers, tmp_path):
    missing = tmp_path / "gone.png"
    with pytest.raises(FileNotFoundError):
        asyncio.run(describe.describe_image(missing, "alice"))
    assert answers[1] == []


def test_app_timeout_exemption_matches_only_single_segment_describe_path():
    import app as app_mod

    assert app_mod._GALLERY_DESCRIBE_PATH_RE.match("/api/gallery/abc123/describe")
    assert not app_mod._GALLERY_DESCRIBE_PATH_RE.match("/api/gallery/a/b/describe")
    assert not app_mod._GALLERY_DESCRIBE_PATH_RE.match("/api/gallery/describe")


def test_a_phone_jpeg_with_a_second_picture_is_described(models, answers, tmp_path):
    """Some phones save a .jpg with an extra picture inside, which Pillow calls MPO."""
    path = tmp_path / "phone.jpg"
    picture = Image.new("RGB", (8, 8), "red")
    picture.save(path, format="MPO", save_all=True, append_images=[Image.new("RGB", (8, 8), "blue")])
    with Image.open(path) as saved:
        assert saved.format == "MPO"
    answers[0]["main-vl"] = "A red square."
    assert asyncio.run(describe.describe_image(path, "alice")) == ("A red square.", "main-vl")
