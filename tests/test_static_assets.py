"""Scripts and styles are kept by the browser, and a change is never missed."""
import json
import os
import re

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from src.app_helpers import serve_html_with_nonce
from src.static_assets import CachedStaticFiles, use_versioned_addresses

FOREVER = "public, max-age=31536000, immutable"


@pytest.fixture
def site(tmp_path):
    root = tmp_path / "static"
    (root / "js").mkdir(parents=True)
    (root / "js" / "main.js").write_text("import './part.js';")
    (root / "js" / "part.js").write_text("export const n = 1;")
    (root / "look.css").write_text("a{}")
    (root / "logo.png").write_bytes(b"png")
    (root / "page.html").write_text(
        '<html><head><link rel="icon" href="/static/logo.png">'
        '<link rel="stylesheet" href="/static/look.css?v=3">'
        '<script nonce="{{CSP_NONCE}}">register("/static/sw.js?v=1")</script>'
        '<script type="module" src="/static/js/main.js"></script></head></html>')
    files = CachedStaticFiles(directory=str(root))
    app = FastAPI()
    app.mount("/static", files)

    @app.get("/")
    def page(request: Request):
        request.state.csp_nonce = "abc"
        return serve_html_with_nonce(request, str(root / "page.html"), files.version)

    return root, TestClient(app)


def address(client, name="js/main.js"):
    return re.search(rf'"(/static/v-[0-9a-f]{{16}}/{re.escape(name)}[^"]*)"', client.get("/").text)[1]


def test_a_page_names_its_sources_by_version(site):
    _, client = site
    html = client.get("/").text
    for name in ("js/main.js", "look.css?v=3"):
        response = client.get(address(client, name))
        assert (response.status_code, response.headers["cache-control"]) == (200, FOREVER)
    # Images keep their address, and so does the worker, whose scope depends on it.
    assert 'href="/static/logo.png"' in html
    assert 'register("/static/sw.js?v=1")' in html


def test_absolute_imports_reach_the_same_copy(site):
    _, client = site
    html = client.get("/").text
    found = re.search(r'<script type="importmap" nonce="abc">(.+?)</script>', html)
    base = address(client).removesuffix("js/main.js")
    assert json.loads(found[1]) == {"imports": {"/static/": base, base: base}}
    assert found.start() < html.index("<link")


@pytest.mark.parametrize("change", [
    lambda root: (root / "js" / "part.js").write_text("export const n = 2;"),
    lambda root: (root / "js" / "new.js").write_text(""),
    lambda root: (root / "look.css").unlink(),
])
def test_any_change_gives_the_next_page_a_new_version(site, change):
    root, client = site
    before = address(client)
    assert address(client) == before
    change(root)
    assert address(client) != before


def test_the_version_depends_on_contents_only(site):
    root, client = site
    before = address(client)
    os.utime(root / "js" / "part.js", ns=(1, 1))
    assert address(client) == before


def test_an_older_page_gets_the_current_file_without_keeping_it(site):
    root, client = site
    part = address(client).replace("main.js", "part.js")
    (root / "js" / "part.js").write_text("export const n = 2;")
    # Before and after another page load has noticed the change.
    for _ in range(2):
        response = client.get(part)
        assert (response.text, response.headers["cache-control"]) == ("export const n = 2;", "no-cache")
        client.get("/")


def test_plain_and_invented_addresses_are_checked_every_time(site):
    _, client = site
    client.get("/")
    assert client.get("/static/js/main.js").headers["cache-control"] == "no-cache"
    assert client.get(f"/static/v-{'0' * 16}/js/main.js").headers["cache-control"] == "no-cache"
    assert "cache-control" not in client.get("/static/logo.png").headers
    missing = client.get(address(client).replace("main.js", "gone.js"))
    assert missing.status_code == 404
    assert missing.headers.get("cache-control") != FOREVER


@pytest.mark.parametrize("name", ["../secret.js", "%2e%2e/secret.js", "..%2fsecret.js", "v-0000000000000000/../../secret.js"])
def test_a_version_does_not_open_other_folders(site, name):
    root, client = site
    (root.parent / "secret.js").write_text("secret")
    base = address(client).removesuffix("js/main.js")
    assert "secret" not in client.get(base + name).text.replace("secret.js", "")


def test_unreadable_static_files_do_not_stop_the_page(site, monkeypatch):
    _, client = site
    monkeypatch.setattr("src.static_assets.StaticVersion._scan", lambda self: (_ for _ in ()).throw(OSError("gone")))
    response = client.get("/")
    assert response.status_code == 200
    assert 'src="/static/js/main.js"' in response.text


def test_a_page_without_sources_is_left_alone():
    assert f'src="/static/v-{"0" * 16}/js/a.js"' in use_versioned_addresses(
        '<SCRIPT src="/static/js/a.js"></SCRIPT>', "0" * 16, "n")
    assert use_versioned_addresses("<p>/static/js/a.js</p>", "0" * 16, "n") == "<p>/static/js/a.js</p>"
