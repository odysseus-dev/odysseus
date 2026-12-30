"""ui.js owns shared auto-scroll state; split module URLs break it."""
import re
from pathlib import Path

from tests.helpers.asset_versions import asset_ref

ROOT = Path(__file__).resolve().parents[1]


def _sources():
    return [
        path.read_text(encoding="utf-8")
        for path in (ROOT / "static").rglob("*")
        if path.suffix in {".js", ".html"}
    ]


def test_every_ui_js_import_resolves_to_one_module_instance():
    pattern = re.compile(r"ui\.js\?v=([A-Za-z0-9_-]+)")
    versions = {match for source in _sources() for match in pattern.findall(source)}
    assert versions == {"20261221smoothscroll1"}, versions


def test_app_bundle_cache_key_was_bumped_for_the_ui_fix():
    index = (ROOT / "static/index.html").read_text(encoding="utf-8")
    sw = (ROOT / "static/sw.js").read_text(encoding="utf-8")
    app = (ROOT / "static/app.js").read_text(encoding="utf-8")
    assert "import uiModule from './js/ui.js?v=20261221smoothscroll1';" in app
    assert asset_ref("/static/app.js") in index
    assert asset_ref("/static/app.js") in sw
