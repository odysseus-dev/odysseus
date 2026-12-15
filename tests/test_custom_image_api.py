import base64
import httpx
from pathlib import Path

from src.custom_image_api import (
    _build_request,
    _extract_image_bytes,
    config_model_id,
    parse_config,
)

ROOT = Path(__file__).resolve().parents[1]


def test_parse_config_defaults_and_custom_fields():
    cfg = parse_config({
        "path": "/generate",
        "method": "GET",
        "response": "image",
        "model": "any-model",
        "fields": {"prompt": "text", "width": "w"},
    })
    assert cfg["method"] == "GET"
    assert cfg["request"] == "params"
    assert cfg["fields"]["prompt"] == "text"
    assert cfg["fields"]["width"] == "w"
    assert cfg["fields"]["height"] == "height"
    assert config_model_id(cfg) == "any-model"


def test_parse_config_rejects_incomplete_or_unsupported():
    assert parse_config("") is None
    assert parse_config("not json") is None
    assert parse_config({"path": "generate"}) is None
    assert parse_config({"path": "/x", "method": "DELETE"}) is None
    assert parse_config({"path": "/x", "response": "zip"}) is None


def test_build_request_maps_canonical_names_to_server_fields():
    cfg = parse_config({
        "path": "/generate",
        "method": "GET",
        "model": "m",
        "model_field": "checkpoint",
        "steps": 12,
        "fields": {"prompt": "text", "width": "w", "height": "h", "steps": "n"},
    })
    payload, width, height = _build_request(cfg, prompt="hello", size="640x480", model_id="m")
    assert (width, height) == (640, 480)
    assert payload == {"text": "hello", "w": 640, "h": 480, "n": 12, "checkpoint": "m"}


def test_extract_raw_and_base64_responses():
    raw_cfg = parse_config({"path": "/g", "response": "image"})
    raw = _extract_image_bytes(raw_cfg, httpx.Response(200, content=b"png"))
    assert raw == {"image_bytes": b"png"}

    b64_cfg = parse_config({"path": "/g", "response": "b64_json"})
    encoded = base64.b64encode(b"img").decode()
    resp = httpx.Response(200, json={"data": [{"b64_json": encoded}]})
    assert _extract_image_bytes(b64_cfg, resp) == {"image_bytes": b"img"}


def test_endpoint_wiring_is_configurable_and_not_hardcoded():
    routes = (ROOT / "routes/model_routes.py").read_text()
    ai = (ROOT / "src/ai_interaction.py").read_text()
    schema = (ROOT / "static/index.html").read_text()
    picker = (ROOT / "static/js/editor/ai-models.js").read_text()
    assert 'image_api: str = Form("")' in routes
    assert '"image_api": _image_api_cfg' in routes
    assert "config_for_url" in ai
    assert "adm-epImageApi" in schema
    assert "ep.image_api ? { gen: true, inpaint: false }" in picker
    assert "const canEdit = caps.inpaint || (caps.gen && !ep.image_api);" in picker
    assert "if (canEdit) {" in picker
    assert "192.168." not in (ROOT / "src/custom_image_api.py").read_text()
