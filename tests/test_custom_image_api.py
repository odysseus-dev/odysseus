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
    assert "m.image_api ? { gen: true, inpaint: false }" in picker
    assert "const canEdit = canInpaint || (canGen && !m.image_api);" in picker
    assert "if (canEdit) {" in picker
    assert "192.168." not in (ROOT / "src/custom_image_api.py").read_text()


def test_custom_image_api_uses_safe_transport_and_blocks_unsafe_redirect(monkeypatch):
    import asyncio
    import src.custom_image_api as mod
    import src.url_safety as url_safety

    src_text = (ROOT / "src/custom_image_api.py").read_text()
    assert "image_http_client" in src_text
    assert "follow_redirects=True" not in src_text

    seen_urls = []

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def request(self, method, url, **kwargs):
            seen_urls.append(url)
            return httpx.Response(
                302,
                headers={"location": "http://169.254.169.254/latest/meta-data/"},
            )

    monkeypatch.setattr(url_safety, "image_http_client", lambda **kw: FakeClient())
    monkeypatch.setattr(
        url_safety,
        "check_outbound_url",
        lambda url, **kw: (False, "link-local") if "169.254.169.254" in url else (True, ""),
    )
    cfg = parse_config({"path": "/generate", "method": "POST", "response": "image"})
    result = asyncio.run(
        mod.generate_image(
            cfg,
            base_url="https://img.example.com/v1",
            prompt="cat",
            size="512x512",
            model_id="m",
        )
    )
    assert "error" in result
    assert "blocked" in result["error"].lower() or "unsafe" in result["error"].lower()
    assert seen_urls == ["https://img.example.com/generate"]


def test_image_api_column_migration_on_existing_database(tmp_path, monkeypatch):
    import sqlite3
    import core.database as db_mod

    db_file = tmp_path / "existing.db"
    conn = sqlite3.connect(db_file)
    conn.execute(
        "CREATE TABLE model_endpoints ("
        "id TEXT PRIMARY KEY, name TEXT, base_url TEXT, is_enabled INTEGER DEFAULT 1)"
    )
    conn.execute(
        "INSERT INTO model_endpoints (id, name, base_url, is_enabled) "
        "VALUES ('ep1', 'Local', 'http://localhost:8000/v1', 1)"
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr(db_mod, "DATABASE_URL", f"sqlite:///{db_file}")
    db_mod._migrate_add_model_endpoint_image_api_column()
    # Repeated migration must be idempotent.
    db_mod._migrate_add_model_endpoint_image_api_column()
    check = sqlite3.connect(db_file)
    try:
        cols = [row[1] for row in check.execute("PRAGMA table_info(model_endpoints)").fetchall()]
        assert "image_api" in cols
        row = check.execute("SELECT id, name, image_api FROM model_endpoints WHERE id='ep1'").fetchone()
        assert row == ("ep1", "Local", None)
    finally:
        check.close()
