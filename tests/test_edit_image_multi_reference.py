"""Multi-image reference support for chat image editing."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = (ROOT / "src" / "tool_schemas.py").read_text(encoding="utf-8")
TOOL = (ROOT / "src" / "tools" / "image.py").read_text(encoding="utf-8")
AI = (ROOT / "src" / "ai_interaction.py").read_text(encoding="utf-8")
ROUTES = (ROOT / "routes" / "chat_routes.py").read_text(encoding="utf-8")


def test_edit_image_schema_accepts_reference_images():
    assert '"reference_image_ids"' in SCHEMA
    assert '"type": "array"' in SCHEMA
    assert "max 4" in SCHEMA


def test_tool_resolves_and_forwards_reference_paths():
    assert "args.get(\"reference_image_ids\")" in TOOL
    assert "def _resolve_reference_path(reference_id" in TOOL
    assert TOOL.count("reference_paths=reference_paths") == 2


def test_model_edit_forwards_references_to_providers():
    assert "reference_paths" in AI
    assert "reference_path_list[:4]" in AI
    assert "image_items" in AI
    assert '"images"' in AI
    assert "input_references" in AI


def test_chat_turn_prompt_splits_source_and_reference_images():
    routes = (ROOT / "routes" / "chat_routes.py").read_text(encoding="utf-8")
    assert "image_id set to the first uploaded image reference" in routes
    assert "reference_image_ids [" in routes
    assert "earlier in this conversation" in routes
    assert "refs_hint" in routes
    assert ", '.join(image_refs) + '. Pass the requested changes" not in routes


def test_model_edit_logs_reference_count():
    assert 'logger.info("Image edit references: %d"' in AI


def test_grok_multi_image_prompt_uses_image_indices():
    assert "<IMAGE_0>" in AI
    assert "is a reference image" in AI


DISPATCH = (ROOT / "src" / "tool_execution.py").read_text()


def test_edit_image_dispatch_passes_session_id_for_auto_references():
    assert "do_edit_image(content, owner=owner, session_id=session_id" in DISPATCH
    assert "def _auto_reference_ids(source_ref: str, prompt_text: str, chat_session_id: str)" in TOOL
    assert "if not reference_ids and session_id and str(image_id).startswith(\"odysseus://attachment/\")" in TOOL
    assert "FROM chat_messages" in TOOL
    assert "attachments = data.get(\"attachments\") or []" in TOOL
    assert "session_id: Optional[str] = None" in TOOL


def test_stream_route_image_edit_sends_extra_attachments_as_references():
    assert "def _image_attachments(chat_handler, att_ids" in ROUTES
    assert "_image_uploads = _image_attachments(chat_handler, att_ids" in ROUTES
    assert "_image_reference_paths = [" in ROUTES
    assert "reference_paths=_image_reference_paths," in ROUTES
