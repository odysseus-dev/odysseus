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


def test_every_static_js_module_resolves_to_one_url():
    """No /static/js module may be imported under two different ?v= URLs."""
    from posixpath import normpath

    by_mod = {}
    pat_js = re.compile(r"""(?:from\s+|import\s*\(\s*|import\s+)['"]([^'"]+\.js(?:\?[^'"]*)?)['"]""")
    pat_html = re.compile(r"""(?:src|href)=['"](/static/js/[^'"]+\.js(?:\?[^'"]*)?)['"]""")

    files = [ROOT / "static/index.html", ROOT / "static/app.js", *sorted((ROOT / "static/js").rglob("*.js"))]
    for path in files:
        if not path.is_file():
            continue
        pat = pat_html if path.suffix == ".html" else pat_js
        for idx, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            for match in pat.finditer(line):
                spec = match.group(1).split("#", 1)[0]
                path_part, _, query = spec.partition("?")
                if path_part.startswith("/static/js/"):
                    resolved = path_part
                elif path_part.startswith("./") or path_part.startswith("../"):
                    resolved = normpath("/" + str(path.parent.relative_to(ROOT).as_posix()) + "/" + path_part)
                else:
                    continue
                if resolved.startswith("/static/js/"):
                    by_mod.setdefault(resolved, {}).setdefault(query or "(none)", []).append(f"{path.relative_to(ROOT)}:{idx}")

    multi = {mod: queries for mod, queries in sorted(by_mod.items()) if len(queries) > 1}
    assert multi == {}, f"Split-loaded JS modules detected: {multi}"
