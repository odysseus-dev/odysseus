"""Unit tests for local OCR fallback in upload_routes and chat_handler."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

import routes.upload_routes as upload_routes
import src.chat_handler as chat_handler


def _upload_endpoint(upload_handler, method, path):
    router, _ = upload_routes.setup_upload_routes(upload_handler)
    matches = [
        route.endpoint
        for route in router.routes
        if getattr(route, "path", None) == path and method in getattr(route, "methods", set())
    ]
    if matches:
        return matches[-1]
    raise RuntimeError(f"{method} {path} not found")


def _make_upload_handler(tmp_path, file_id, file_path):
    handler = MagicMock()
    handler.upload_dir = str(tmp_path)
    handler.validate_upload_id.return_value = True
    info = {
        "id": file_id,
        "name": file_path.name,
        "mime": "image/png",
        "owner": "alice",
        "path": str(file_path),
    }
    handler.get_upload_info.return_value = info
    handler._load_upload_index.return_value = {file_id: info}
    handler.resolve_upload.return_value = info
    handler._find_upload_path.return_value = str(file_path)
    handler.is_image_file.return_value = True
    return handler


def _req(user="alice"):
    auth_mgr = SimpleNamespace(is_configured=True, is_admin=lambda u: False)
    return SimpleNamespace(
        state=SimpleNamespace(current_user=user, delegated_token_scope=None),
        app=SimpleNamespace(state=SimpleNamespace(auth_manager=auth_mgr)),
        headers={},
    )


async def test_upload_vision_falls_back_to_local_ocr_when_vl_fails(tmp_path, monkeypatch):
    img = tmp_path / "scan.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n")
    file_id = "a" * 32
    handler = _make_upload_handler(tmp_path, file_id, img)

    monkeypatch.setattr("src.document_processor.analyze_image_with_vl_result", lambda p, owner=None: (_ for _ in ()).throw(RuntimeError("vl offline")))
    monkeypatch.setattr("src.agent_tools.ocr_engine.extract_image_text", lambda p: {"text": "Invoice #1042"})

    endpoint = _upload_endpoint(handler, "GET", "/api/upload/{file_id}/vision")
    res = await endpoint(request=_req(), file_id=file_id, force=True)

    assert res["cached"] is False
    assert "Local OCR text" in res["text"]
    assert "Invoice #1042" in res["text"]


async def test_upload_vision_falls_back_to_local_ocr_on_bracket_placeholder(tmp_path, monkeypatch):
    img = tmp_path / "receipt.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n")
    file_id = "b" * 32
    handler = _make_upload_handler(tmp_path, file_id, img)

    monkeypatch.setattr("src.document_processor.analyze_image_with_vl_result", lambda p, owner=None: {"text": "[Vision model not configured]", "model": ""})
    monkeypatch.setattr("src.agent_tools.ocr_engine.extract_image_text", lambda p: {"text": "Total 42.00"})

    endpoint = _upload_endpoint(handler, "GET", "/api/upload/{file_id}/vision")
    res = await endpoint(request=_req(), file_id=file_id, force=True)

    assert "Local OCR text" in res["text"]
    assert "Total 42.00" in res["text"]


async def test_upload_vision_raises_500_when_both_vl_and_ocr_fail(tmp_path, monkeypatch):
    img = tmp_path / "broken.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n")
    file_id = "c" * 32
    handler = _make_upload_handler(tmp_path, file_id, img)

    monkeypatch.setattr("src.document_processor.analyze_image_with_vl_result", lambda p, owner=None: (_ for _ in ()).throw(RuntimeError("vl down")))
    monkeypatch.setattr("src.agent_tools.ocr_engine.extract_image_text", lambda p: {"text": ""})

    endpoint = _upload_endpoint(handler, "GET", "/api/upload/{file_id}/vision")
    with pytest.raises(HTTPException) as exc:
        await endpoint(request=_req(), file_id=file_id, force=True)

    assert exc.value.status_code == 500


async def test_chat_handler_local_ocr_when_vision_disabled(tmp_path, monkeypatch):
    img = tmp_path / "note.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n")
    att_id = "d" * 32
    handler = _make_upload_handler(tmp_path, att_id, img)

    monkeypatch.setattr(chat_handler, "UPLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(chat_handler, "extract_urls", lambda msg: [])
    monkeypatch.setattr(chat_handler, "model_supports_vision", lambda *a, **kw: False)
    monkeypatch.setattr(chat_handler, "build_user_content", lambda msg, *a, **kw: msg)
    monkeypatch.setattr("src.settings.get_setting", lambda key, default=None: False if key == "vision_enabled" else default)
    monkeypatch.setattr("src.agent_tools.ocr_engine.extract_image_text", lambda p: {"text": "Meeting at 3pm"})

    ch = chat_handler.ChatHandler(MagicMock(), MagicMock(), MagicMock(), MagicMock(), MagicMock(), handler)
    sess = SimpleNamespace(id="sess-1", owner="alice", model="text-only", endpoint_url="")
    enhanced, _, _, _, meta = await ch.preprocess_message("read this", [att_id], sess)

    assert "Local OCR text" in enhanced
    assert "Meeting at 3pm" in enhanced
    assert meta[0]["vision_model"] == "local-ocr"
    assert (tmp_path / ".vision" / f"{att_id}.txt").is_file()


async def test_chat_handler_local_ocr_when_vl_returns_placeholder(tmp_path, monkeypatch):
    img = tmp_path / "doc.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n")
    att_id = "e" * 32
    handler = _make_upload_handler(tmp_path, att_id, img)

    monkeypatch.setattr(chat_handler, "UPLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(chat_handler, "extract_urls", lambda msg: [])
    monkeypatch.setattr(chat_handler, "model_supports_vision", lambda *a, **kw: False)
    monkeypatch.setattr(chat_handler, "build_user_content", lambda msg, *a, **kw: msg)
    monkeypatch.setattr(
        chat_handler,
        "analyze_image_with_vl_result",
        lambda path, owner=None: {"text": "[No vision model configured]", "model": ""},
    )
    monkeypatch.setattr("src.settings.get_setting", lambda key, default=None: True if key == "vision_enabled" else default)
    monkeypatch.setattr("src.agent_tools.ocr_engine.extract_image_text", lambda p: {"text": "Signed OK"})

    ch = chat_handler.ChatHandler(MagicMock(), MagicMock(), MagicMock(), MagicMock(), MagicMock(), handler)
    sess = SimpleNamespace(id="sess-2", owner="alice", model="text-only", endpoint_url="")
    enhanced, _, _, _, meta = await ch.preprocess_message("check this", [att_id], sess)

    assert "Local OCR text" in enhanced
    assert "Signed OK" in enhanced
    assert "[Image description" not in enhanced
    assert meta[0]["vision_model"] == "local-ocr"


async def test_local_ocr_text_returns_none_on_engine_error(monkeypatch):
    monkeypatch.setattr(
        "src.agent_tools.ocr_engine.extract_image_text",
        lambda p: (_ for _ in ()).throw(RuntimeError("tesseract missing")),
    )
    result = await chat_handler._local_ocr_text("/nonexistent/image.png")
    assert result is None
