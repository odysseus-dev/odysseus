"""Run the shipped "is the image editor mounted?" guards against a real DOM.

_buildEditor() replaces the container's class with `gallery-editor` and
closeEditor() leaves it there, so a `.gallery-editor` descendant never exists
and the class alone cannot tell the editor from the Edit tab landing. Each
guard below is extracted from its file with acorn and run in Chromium with
its neighbouring flags (isEditorOpen(), __galleryEditLive) forced false, so
only the DOM check decides the outcome.
"""
import json
import os
import subprocess
from pathlib import Path

import pytest

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

ROOT = Path(__file__).resolve().parents[1]

# Top-level helpers the guards may call; extracted when present so the call
# sites run against the real helper rather than a stub.
HELPERS = ("_editorMounted", "_galleryEditMounted", "_galleryEditorMounted")

EXTRACT = r"""
const fs = require('node:fs'), acorn = require('acorn');
const out = {};
function parse(file) {
  const source = fs.readFileSync(file, 'utf8');
  return [source, acorn.parse(source, { ecmaVersion: 'latest', sourceType: 'module' })];
}
function walk(node, visit) {
  if (!node || typeof node !== 'object') return;
  visit(node);
  for (const value of Object.values(node)) {
    if (Array.isArray(value)) value.forEach(v => walk(v, visit));
    else if (value && typeof value === 'object') walk(value, visit);
  }
}
const helpers = new Set(HELPERS);
for (const [key, file] of [['gallery', 'static/js/gallery.js'], ['editor', 'static/js/galleryEditor.js'], ['ui', 'static/js/ui.js']]) {
  const [source, tree] = parse(file);
  const text = n => source.slice(n.start, n.end);
  const found = { helpers: {} };
  for (const node of tree.body) {
    if (node.type === 'FunctionDeclaration' && helpers.has(node.id.name)) found.helpers[node.id.name] = text(node);
  }
  walk(tree, node => {
    if (node.type === 'FunctionDeclaration' && node.id?.name === '_doCloseGallery') found.doClose = text(node);
    if (node.type === 'AssignmentExpression' && node.left.type === 'MemberExpression'
        && node.left.property?.name === '__galleryEditorSetupCancelHandler') found.cancel = text(node.right);
    if (node.type === 'AssignmentExpression' && node.left.name === '_escHandler'
        && node.right.type === 'ArrowFunctionExpression') found.esc = text(node.right);
    if (node.type === 'CallExpression' && node.callee?.property?.name === 'addEventListener'
        && node.callee.object?.name === 'document' && node.arguments[0]?.value === 'keydown'
        && /gallery-editor-container/.test(text(node.arguments[1] || node))) found.uiEsc = text(node.arguments[1]);
  });
  out[key] = found;
}
process.stdout.write(JSON.stringify(out));
"""

# Runs `source` with every free identifier resolved through a scope: names in
# `overrides` win, real browser globals pass through, anything else becomes a
# recording stub (callable, with stub properties) so module-private
# collaborators the guard never reaches stay inert.
HARNESS = r"""
window.__runGuard = (source, overrides) => {
  const calls = [];
  const stub = (path) => new Proxy(function () {}, {
    get: (_t, key) => (key === Symbol.toPrimitive ? undefined : stub(`${path}.${String(key)}`)),
    apply: (_t, _this, args) => { calls.push([path, ...args.map(a => (typeof a === 'string' ? a : typeof a))]); },
  });
  const local = { ...overrides };
  const scope = new Proxy(local, {
    has: (_t, key) => key !== Symbol.unscopables,
    get: (_t, key) => {
      if (key === Symbol.unscopables) return undefined;
      if (key in local) return local[key];
      if (key in globalThis) {
        // `with` calls a resolved function with the scope as `this`; DOM
        // functions such as getComputedStyle need the window instead.
        // Constructors (Set, Object, ...) are left unbound to keep statics.
        const value = globalThis[key];
        return typeof value === 'function' && /^[a-z]/.test(key) ? value.bind(globalThis) : value;
      }
      return stub(String(key));
    },
    set: (_t, key, value) => { local[key] = value; return true; },
  });
  // Sloppy-mode Function so `with` can supply the guard's free variables.
  const fn = new Function('scope', `with (scope) { return (${source}); }`)(scope);
  return { fn, calls, scope: local };
};
"""

STATES = {
    # The editor as _buildEditor() leaves it: class moved onto the container.
    "mounted": '<div class="gallery-editor" id="gallery-editor-container" style="display:flex">'
               '<div class="ge-topbar"></div><div class="ge-editor-body"></div></div>',
    # Edit tab landing after one open/close: the stale class is still there.
    "landing-after-close": '<div class="gallery-editor" id="gallery-editor-container" style="display:flex">'
                           '<div class="gallery-editor-landing"></div></div>',
    # Edit tab landing before the editor was ever opened.
    "landing-fresh": '<div class="gallery-editor-container" id="gallery-editor-container" style="display:flex">'
                     '<div class="gallery-editor-landing"></div></div>',
}


@pytest.fixture(scope="module")
def sources():
    script = EXTRACT.replace("HELPERS", json.dumps(list(HELPERS)))
    result = subprocess.run(["node", "-e", script], cwd=ROOT, capture_output=True, text=True, check=True)
    data = json.loads(result.stdout)
    assert data["gallery"].get("cancel"), "setup-cancel handler not found in gallery.js"
    assert data["gallery"].get("esc"), "_escHandler not found in gallery.js"
    assert data["gallery"].get("doClose"), "_doCloseGallery not found in gallery.js"
    assert data["editor"]["helpers"].get("_galleryEditMounted"), "_galleryEditMounted not found"
    assert data["ui"].get("uiEsc"), "ui.js Escape listener not found"
    return data


@pytest.fixture(scope="module")
def browser_instance():
    if sync_playwright is None:
        pytest.fail("playwright is required for gallery editor browser tests. Install requirements-dev.txt")
    with sync_playwright() as playwright:
        launch_kwargs = {"headless": True, "args": ["--disable-dev-shm-usage", "--no-sandbox"]}
        if os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"):
            launch_kwargs["executable_path"] = os.environ["PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"]
        browser = playwright.chromium.launch(**launch_kwargs)
        try:
            yield browser
        finally:
            if browser.is_connected():
                browser.close()


@pytest.fixture
def page(browser_instance):
    context = browser_instance.new_context()
    try:
        page = context.new_page()
        yield page
    finally:
        context.close()


def _mount(page, state):
    page.set_content(
        '<div class="modal" id="gallery-modal"><button id="gallery-editor-tab" class="active"></button>'
        + STATES[state] + "</div>"
    )
    page.evaluate(HARNESS)


def _run(page, file_sources, body, state):
    _mount(page, state)
    return page.evaluate(
        """([helpers, source, body]) => {
          const overrides = { isEditorOpen: () => false, _editorLoading: false };
          window.__galleryEditLive = false;
          window.__galleryAllowCloseEditor = false;
          // Helpers resolve through the same scope as the guard that calls them.
          const shared = window.__runGuard('null', overrides).scope;
          for (const [name, src] of Object.entries(helpers)) {
            shared[name] = window.__runGuard(src, shared).fn;
          }
          const run = window.__runGuard(source, shared);
          return new Function('run', body)(run);
        }""",
        [file_sources["helpers"], file_sources["_src"], body],
    )


def _with(file_sources, key):
    return {**file_sources, "_src": file_sources[key]}


@pytest.mark.parametrize("state,expect_landing", [
    ("mounted", False),
    ("landing-after-close", True),
    ("landing-fresh", True),
])
def test_setup_cancel_handler_restores_landing_only_when_editor_is_gone(page, sources, state, expect_landing):
    rendered = _run(page, _with(sources["gallery"], "cancel"), """
      run.fn();
      return run.calls.some(c => c[0] === '_renderEditorLanding');
    """, state)
    assert rendered is expect_landing


@pytest.mark.parametrize("state,expect_editor_owns_escape", [
    ("mounted", True),
    ("landing-after-close", False),
    ("landing-fresh", False),
])
def test_gallery_escape_keeps_the_gallery_open_while_editor_is_mounted(page, sources, state, expect_editor_owns_escape):
    result = _run(page, _with(sources["gallery"], "esc"), """
      let delegated = 0;
      window.__galleryEditorHandleEscape = () => { delegated++; };
      const e = { key: 'Escape', prevented: false, preventDefault() { this.prevented = true; }, stopImmediatePropagation() {} };
      run.fn(e);
      return { closed: run.calls.some(c => c[0] === 'closeGallery'), delegated, prevented: e.prevented };
    """, state)
    if expect_editor_owns_escape:
        assert result == {"closed": False, "delegated": 1, "prevented": True}
    else:
        assert result == {"closed": True, "delegated": 0, "prevented": False}


@pytest.mark.parametrize("state,expect_refused", [
    ("mounted", True),
    ("landing-after-close", False),
    ("landing-fresh", False),
])
def test_close_gallery_refuses_while_editor_is_mounted(page, sources, state, expect_refused):
    result = _run(page, _with(sources["gallery"], "doClose"), """
      run.fn();
      return {
        toast: run.calls.some(c => c[0] === 'uiModule.showToast' && c[1] === 'Close the edit tab first'),
        closedEditor: run.calls.some(c => c[0] === 'closeEditor'),
      };
    """, state)
    assert result == {"toast": expect_refused, "closedEditor": not expect_refused}


@pytest.mark.parametrize("state,expected", [
    ("mounted", True),
    ("landing-after-close", False),
    ("landing-fresh", False),
])
def test_editor_module_mounted_helper_matches_the_built_editor(page, sources, state, expected):
    editor = sources["editor"]
    mounted = _run(page, {**editor, "_src": editor["helpers"]["_galleryEditMounted"]}, "return run.fn();", state)
    assert mounted is expected


@pytest.mark.parametrize("state,expect_swallowed", [
    ("mounted", True),
    ("landing-after-close", False),
    ("landing-fresh", False),
])
def test_global_escape_leaves_the_gallery_to_the_mounted_editor(page, sources, state, expect_swallowed):
    swallowed = _run(page, _with(sources["ui"], "uiEsc"), """
      const e = { key: 'Escape', defaultPrevented: false, target: document.body, stopped: false,
                  preventDefault() {}, stopImmediatePropagation() { this.stopped = true; } };
      run.fn(e);
      return e.stopped;
    """, state)
    assert swallowed is expect_swallowed
