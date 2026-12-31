"""Service-worker cache policy for the /static/ scope.

The worker is registered at /static/sw.js without a scope, so it only controls
/static/ clients. The SPA root is outside that scope, which means an ordinary
page load never populates the worker's cache: anything the lazy editor graph
imports must be in the precache lists, shared modules included. The real
browser upgrade/offline proof lives in
tests/e2e/photo-editor/offline-upgrade.spec.js.
"""
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from urllib.parse import urljoin

import pytest

from tests.helpers.stylesheets import stylesheet_cache_version

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "static"
JS_DIR = STATIC / "js"
SW = (STATIC / "sw.js").read_text(encoding="utf-8")

_STATIC_IMPORT = re.compile(
    r"""(?:^|\n)\s*(?:import\s+(?:[^;'"()]*?\s+from\s+)?|export\s+(?:\*|\{[^}]*\})\s+from\s+)['"]([^'"]+)['"]"""
)


def _list(name: str) -> set[str]:
    block = re.search(rf"const {name} = \[(.*?)\];", SW, re.S)
    assert block, f"{name} not found in static/sw.js"
    return set(re.findall(r"'([^']+)'", block.group(1)))


def _fetch_handler() -> str:
    start = SW.index("self.addEventListener('fetch'")
    return SW[start:]


def _static_import_graph(entry: str) -> set[str]:
    """Modules reachable from ``entry`` through static imports, as the exact
    ``path?query`` identity each importer requests (relative to ``static/js``)."""
    seen: set[str] = set()
    stack = [entry]
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        source = (JS_DIR / current.split("?")[0]).read_text(encoding="utf-8")
        for spec in _STATIC_IMPORT.findall(source):
            if not spec.startswith("."):
                continue
            path, _, query = spec.partition("?")
            target = os.path.normpath(os.path.join(os.path.dirname(current.split("?")[0]), path))
            stack.append(f"{target}?{query}" if query else target)
    return seen


def _lazy_editor_graph() -> set[str]:
    panels = (JS_DIR / "panels.js").read_text(encoding="utf-8")
    entry = re.search(r"import\(['\"]\./(galleryEditor\.js(?:\?[^'\"]+)?)['\"]\)", panels)
    assert entry, "panels.js must lazily import galleryEditor.js"
    return _static_import_graph(entry.group(1))


def _settings_entry() -> str:
    entries = [url for url in _list("PRECACHE") if url.startswith("/static/js/settings.js?")]
    assert len(entries) == 1, entries
    return entries[0].removeprefix("/static/js/")


def test_every_module_in_the_lazy_editor_graph_is_precached_with_its_exact_url():
    graph = _lazy_editor_graph()
    assert len(graph) > 100, len(graph)
    precached = _list("PRECACHE") | _list("PANEL_PRECACHE")
    missing = sorted(f"/static/js/{module}" for module in graph if f"/static/js/{module}" not in precached)
    assert not missing, (
        "the editor imports these modules, but the /static/-scoped worker never "
        f"sees the SPA page load that would cache them: {missing}"
    )


def test_app_preload_and_script_share_the_stylesheet_precache_version():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    expected = f"/static/app.js?v={stylesheet_cache_version()}"
    for attribute in ("href", "src"):
        assert re.findall(rf'''{attribute}=["'](/static/app\.js[^"']*)["']''', html) == [expected]
    assert expected in _list("PRECACHE")


def test_execution_policy_and_its_static_imports_are_precached():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    entries = re.findall(r'''src=["']/static/js/(executionPolicy\.js[^"']*)["']''', html)
    assert len(entries) == 1
    entry = entries[0]
    shell = _list("PRECACHE")
    assert f"/static/js/{entry}" in shell
    urls = {urljoin("/static/js/", module) for module in _static_import_graph(entry)}
    missing = urls - shell - _list("PANEL_PRECACHE")
    assert not missing, sorted(missing)


def test_every_module_in_the_settings_static_graph_is_precached_with_its_exact_url():
    """Static URL coverage only.

    A module graph fails to load when any member is missing, so the whole
    static import graph of settings.js needs an entry, not just its newest
    modules. This does not prove the worker installs or that Settings opens
    offline; tests/browser/test_settings_offline_upgrade.mjs does.
    """
    graph = _static_import_graph(_settings_entry())
    assert len(graph) > 60, len(graph)
    assert any(module.startswith("settings/") for module in graph)
    precached = _list("PRECACHE") | _list("PANEL_PRECACHE")
    missing = sorted(f"/static/js/{module}" for module in graph if f"/static/js/{module}" not in precached)
    assert not missing, f"offline Settings needs these modules in the precache lists: {missing}"


def test_every_module_in_the_markdown_static_graph_is_precached_with_its_exact_url():
    graph = _static_import_graph("markdown.js")
    assert any(module.endswith("dompurify/purify.es.mjs") for module in graph), graph
    precached = _list("PRECACHE") | _list("PANEL_PRECACHE")
    missing = sorted(
        url for module in graph
        for url in [
            os.path.normpath("/static/js/" + module.split("?")[0])
            + (("?" + module.split("?", 1)[1]) if "?" in module else "")
        ]
        if url not in precached
    )
    assert not missing, f"offline markdown.js needs these modules in the precache lists: {missing}"


def test_no_precache_url_is_listed_twice():
    entries = re.findall(r"^\s+'(/[^']+)',$", SW, re.M)
    duplicates = sorted({url for url in entries if entries.count(url) > 1})
    # The editor toolbar module is already listed in both groups by design.
    assert duplicates == ["/static/js/editor/build/toolbar.js?v=20261010brushpresets"], duplicates


def test_worker_keeps_the_static_scope():
    index = (STATIC / "index.html").read_text(encoding="utf-8")
    registrations = re.findall(r"serviceWorker\.register\(([^)]*)\)", index)
    assert registrations == ["'/static/sw.js?v=20260916autoscroll1'"]
    assert "Service-Worker-Allowed" not in (ROOT / "app.py").read_text(encoding="utf-8")


def test_fetch_handler_ignores_cross_origin_api_and_non_get_requests():
    handler = _fetch_handler()
    api_guard = handler.index("url.pathname.startsWith('/api/') || e.request.method !== 'GET') return;")
    origin_guard = handler.index("if (url.origin !== self.location.origin) return;")
    first_respond = handler.index("e.respondWith(")
    assert api_guard < origin_guard < first_respond


def test_offline_fallback_ignores_only_an_origin_vary_inside_the_current_cache():
    helper = SW[SW.index("async function cachedStaticFile(url)"):SW.index("self.addEventListener('fetch'")]
    assert "const cache = await caches.open(CACHE_NAME);" in helper
    assert "await cache.match(request);" in helper
    assert "cache.matchAll(request, { ignoreVary: true })" in helper
    assert ".every(name => name === 'origin')" in helper
    assert ": Response.error();" in helper
    # No other lookup may relax Vary or search caches left by other versions.
    assert SW.count("ignoreVary") == 1
    assert "caches.match(" not in _fetch_handler()
    assert ".catch(() => cachedStaticFile(url))" in _fetch_handler()


def test_cache_name_matches_versioned_precache_contract():
    """Verify service-worker CACHE_NAME follows the versioned schema:
    odysseus-v<digits>-<slug>
    and matches the current release/precache identifier.
    """
    m = re.search(r"^const CACHE_NAME = '([^']+)';", SW, re.M)
    assert m, "const CACHE_NAME declaration not found in static/sw.js"
    cache_name = m.group(1)

    match = re.fullmatch(r"odysseus-v(\d+)-([a-z0-9-]+)", cache_name)
    assert match, f"CACHE_NAME '{cache_name}' does not match schema odysseus-v<digits>-<slug>"
    assert match.group(2) == "pr40-editor-precache", f"Expected active slug 'pr40-editor-precache', got '{match.group(2)}'"


def test_activation_removes_every_other_cache_version():
    assert re.search(r"const CACHE_NAME = 'odysseus-v\d+-[a-z0-9-]+';", SW)
    activate = SW[SW.index("self.addEventListener('activate'"):SW.index("async function cachedStaticFile")]
    assert "keys.filter(k => k !== CACHE_NAME).map(k => caches.delete(k))" in activate
    assert "self.clients.claim()" in activate


def test_mjs_assets_use_network_first_and_vary_origin_offline_fallback():
    """Verify .mjs ES modules (including DOMPurify) are precached, served
    network-first online, and resolved through cachedStaticFile() offline when
    the cached response carries Vary: Origin."""
    assert "/static/lib/dompurify/purify.es.mjs" in _list("PRECACHE")
    if not shutil.which("node"):
        pytest.skip("node is required to execute static/sw.js fetch handler")

    script = r"""
const fs = require('fs');
const vm = require('vm');
const handlers = {};
const source = fs.readFileSync('static/sw.js', 'utf8');
const current = source.match(/const CACHE_NAME = '([^']+)'/)[1];

function makeResponse(body, headers = {}) {
  const map = new Map(Object.entries(headers).map(([k, v]) => [k.toLowerCase(), v]));
  const resp = {
    ok: true,
    status: 200,
    body,
    headers: { get: (k) => map.get(String(k).toLowerCase()) ?? null },
    clone() { return makeResponse(body, headers); },
  };
  return resp;
}

let networkOnline = true;
const cacheStore = new Map([
  ['/static/lib/dompurify/purify.es.mjs', makeResponse('cached-purify', { Vary: 'Origin' })],
  ['/static/lib/dompurify/purify.es.mjs?v=1', makeResponse('cached-purify-q', { Vary: 'Origin' })],
  ['/static/js/markdown.js', makeResponse('cached-md', { Vary: 'Origin' })],
]);

const keyOf = req => typeof req === 'string' ? req : new URL(req.url).pathname + new URL(req.url).search;
class FakeResponse {
  constructor(body, init) { this.body = body; this.status = init.status; this.headers = init.headers; }
  static error() { return { ok: false, type: 'error' }; }
}

const fakeCache = {
  async match(req) {
    // Simulate strict Vary: Origin mismatch when an Origin header is present on the module request.
    if (req.originHeader) return undefined;
    return cacheStore.get(keyOf(req));
  },
  async matchAll(req, opts) {
    if (!opts || !opts.ignoreVary) return [];
    const hit = cacheStore.get(keyOf(req));
    return hit ? [hit] : [];
  },
  async put(req, res) {
    cacheStore.set(keyOf(req), res);
  },
};

vm.runInNewContext(source, {
  URL,
  Response: FakeResponse,
  self: {
    location: { origin: 'http://127.0.0.1:7000' },
    addEventListener: (event, cb) => { handlers[event] = cb; },
    skipWaiting() {},
    clients: { claim: () => Promise.resolve() },
  },
  caches: {
    async open(name) {
      if (name !== current) throw new Error('unexpected cache ' + name);
      return fakeCache;
    },
  },
  async fetch(req) {
    if (!networkOnline) throw new TypeError('offline');
    const url = typeof req === 'string' ? req : req.url;
    return makeResponse('network:' + new URL(url).pathname + new URL(url).search, { Vary: 'Origin' });
  },
});

async function dispatch(pathWithQuery, originHeader = 'http://127.0.0.1:7000') {
  let responsePromise = null;
  handlers.fetch({
    request: { url: 'http://127.0.0.1:7000' + pathWithQuery, method: 'GET', mode: 'cors', originHeader },
    respondWith(p) { responsePromise = p; },
  });
  return await responsePromise;
}

(async () => {
  const onlineMjs = await dispatch('/static/lib/dompurify/purify.es.mjs');
  const onlineQueryMjs = await dispatch('/static/lib/dompurify/purify.es.mjs?v=1');
  const version = '/static/v-0123456789abcdef/js/';
  const onlineVersioned = await dispatch(version + 'late.js?v=2');
  networkOnline = false;
  const offlineVersioned = await dispatch(version + 'late.js?v=2');
  const offlinePrecached = await dispatch('/static/v-fedcba9876543210/js/markdown.js');
  const offlineMissing = await dispatch(version + 'missing.js');
  const offlineMjs = await dispatch('/static/lib/dompurify/purify.es.mjs');
  const offlineQueryMjs = await dispatch('/static/lib/dompurify/purify.es.mjs?v=1');
  const offlineJs = await dispatch('/static/js/markdown.js');
  process.stdout.write(JSON.stringify({
    onlineMjs: onlineMjs.body,
    onlineQueryMjs: onlineQueryMjs.body,
    offlineMjs: offlineMjs.body,
    offlineQueryMjs: offlineQueryMjs.body,
    offlineJs: offlineJs.body,
    onlineVersioned: onlineVersioned.body,
    offlineVersioned: offlineVersioned.body,
    keptAt: [...cacheStore.keys()].filter(key => key.includes('late.js')),
    offlinePrecached: offlinePrecached.body,
    offlineMissing: offlineMissing.type,
  }));
})().catch((err) => { console.error(err); process.exit(1); });
"""
    proc = subprocess.run(["node", "-e", script], cwd=ROOT, text=True, capture_output=True, timeout=15)
    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout)
    assert result["onlineMjs"] == "network:/static/lib/dompurify/purify.es.mjs"
    assert result["onlineQueryMjs"] == "network:/static/lib/dompurify/purify.es.mjs?v=1"
    assert result["offlineMjs"] == "network:/static/lib/dompurify/purify.es.mjs"
    assert result["offlineQueryMjs"] == "network:/static/lib/dompurify/purify.es.mjs?v=1"
    assert result["offlineJs"] == "cached-md"
    # Versioned addresses share the copy kept under the plain one, whatever the version.
    assert result["onlineVersioned"] == "network:/static/v-0123456789abcdef/js/late.js?v=2"
    assert result["offlineVersioned"] == result["onlineVersioned"]
    assert result["keptAt"] == ["/static/js/late.js?v=2"]
    assert result["offlinePrecached"] == "cached-md"
    assert result["offlineMissing"] == "error"
