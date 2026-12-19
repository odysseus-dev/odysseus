"""Behaviour contract for the editor's server-backed draft autosave.

Drives `static/js/editor/draft-persistence.js` in Node with fake timers,
a scripted `fetch`, and stub DOM/sessionStorage, so the save state machine
(debounce, coalescing, retry, stale-session drop) and the request shapes are
pinned by behaviour rather than by source strings.
"""

import json
import subprocess
import textwrap
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
MODULE = (ROOT / "static/js/editor/draft-persistence.js").as_uri()
STATE = (ROOT / "static/js/editor/state.js").as_uri()
CODEC = (ROOT / "static/js/editor/document-codec.js").as_uri()

PRELUDE = """
const timers = [];
let now = 0;
let nextTimerId = 1;
globalThis.setTimeout = (fn, ms = 0) => {
  const id = nextTimerId++;
  timers.push({ id, at: now + Number(ms || 0), fn });
  return id;
};
globalThis.clearTimeout = (id) => {
  const index = timers.findIndex(timer => timer.id === id);
  if (index >= 0) timers.splice(index, 1);
};
const flush = async () => { for (let i = 0; i < 20; i += 1) await new Promise(resolve => setImmediate(resolve)); };
async function advance(ms) {
  const target = now + ms;
  for (;;) {
    timers.sort((a, b) => a.at - b.at || a.id - b.id);
    const due = timers[0];
    if (!due || due.at > target) break;
    timers.shift();
    now = due.at;
    due.fn();
    await flush();
  }
  now = target;
  await flush();
}

const storage = new Map();
globalThis.sessionStorage = {
  setItem: (key, value) => storage.set(key, String(value)),
  getItem: key => (storage.has(key) ? storage.get(key) : null),
  removeItem: key => storage.delete(key),
};
const statusEl = { textContent: '', dataset: {}, closest: () => null };
const saveBtn = { title: '', attrs: {}, setAttribute(k, v) { this.attrs[k] = v; }, querySelectorAll: () => [] };
globalThis.document = {
  getElementById: id => (id === 'ge-draft-status' ? statusEl : id === 'ge-save-menu-btn' ? saveBtn : null),
  createElement: () => ({ width: 0, height: 0, getContext: () => ({ drawImage() {} }), toDataURL: () => 'data:image/jpeg;base64,THUMB' }),
};
globalThis.window = globalThis;
window.location = { search: '' };

const requests = [];
const pending = [];
globalThis.fetch = (url, opts = {}) => new Promise((resolve, reject) => {
  requests.push({ url, method: opts.method || 'GET', body: opts.body, credentials: opts.credentials, headers: opts.headers });
  pending.push({ resolve, reject });
});
const reply = (status, data) => {
  const p = pending.shift();
  p.resolve({ ok: status >= 200 && status < 300, status, json: async () => data });
};
const toasts = [];
const uiModule = { showToast: (msg, ms) => toasts.push([msg, ms]) };
const flatten = () => ({ width: 640, height: 480 });

const canvas = (name, w = 4, h = 3) => ({ width: w, height: h, toDataURL: () => `data:image/png;base64,${name}` });
function openDocument() {
  state.editorOpen = true;
  state.editorSessionToken += 1;
  state.layers = [{ id: 'L1', name: 'Background', canvas: canvas('L1'), masks: [], effects: [] }];
  state.imgWidth = 4;
  state.imgHeight = 3;
  state.imageId = null;
  state.draftId = null;
  state.draftName = 'Untitled';
  state.documentRevision = 1;
  state.savedRevision = 0;
  state.persistDirty = false;
  state.persistInFlight = null;
  state.persistRetryCount = 0;
  state.persistErrorMessage = null;
}
const status = () => statusEl.dataset.state;
const out = (value) => console.log(JSON.stringify(value));
"""


def run_node(body: str):
    script = "\n".join([
        f"import {{ state }} from {json.dumps(STATE)};",
        f"import {{ serializeEditorDocument }} from {json.dumps(CODEC)};",
        f"import {{ createDraftPersistence }} from {json.dumps(MODULE)};",
        PRELUDE,
        "const dp = createDraftPersistence({ flatten, uiModule });",
        "openDocument();",
        textwrap.dedent(body),
    ])
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script], cwd=ROOT,
        text=True, capture_output=True, check=True,
    )
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_first_save_is_immediate_and_records_the_recovery_anchor():
    result = run_node(
        """
        dp.schedulePersist();
        const pendingStatus = status();
        await advance(0);
        const first = requests[0];
        reply(200, { id: 'draft-1' });
        await flush();
        out({
          pendingStatus,
          url: first.url, method: first.method, credentials: first.credentials,
          contentType: first.headers['Content-Type'],
          draftId: state.draftId, savedRevision: state.savedRevision, status: status(),
          anchor: JSON.parse(sessionStorage.getItem('odysseus-gallery-active-editor-v1')),
          inFlight: state.persistInFlight,
        });
        """
    )
    assert result == {
        "pendingStatus": "pending",
        "url": "/api/editor-drafts", "method": "POST", "credentials": "same-origin",
        "contentType": "application/json",
        "draftId": "draft-1", "savedRevision": 1, "status": "saved",
        "anchor": {
            "imageUrl": None, "imageId": None, "draftId": "draft-1",
            "draftName": "Untitled", "width": 4, "height": 3,
        },
        "inFlight": None,
    }


def test_existing_draft_saves_are_debounced_into_one_put():
    result = run_node(
        """
        state.draftId = 'draft-1';
        dp.schedulePersist();
        await advance(100);
        dp.schedulePersist();
        await advance(100);
        dp.schedulePersist();
        await advance(199);
        const beforePending = status() || null;
        await advance(1);
        const afterPending = status();
        await advance(599);
        const before = requests.length;
        await advance(1);
        out({ beforePending, afterPending, before, after: requests.length, url: requests[0].url, method: requests[0].method });
        """
    )
    assert result == {
        "beforePending": None,
        "afterPending": "pending",
        "before": 0, "after": 1,
        "url": "/api/editor-drafts/draft-1", "method": "PUT",
    }


def test_concurrent_saves_coalesce_into_one_follow_up():
    result = run_node(
        """
        state.draftId = 'draft-1';
        const first = dp.persistDraft();
        await flush();
        state.documentRevision = 2;
        dp.persistDraft();
        await flush();
        const whileInFlight = { requests: requests.length, dirty: state.persistDirty, status: status() };
        reply(200, { id: 'draft-1' });
        await first;
        await flush();
        const afterFirst = { status: status(), savedRevision: state.savedRevision, dirty: state.persistDirty };
        await advance(800);
        out({ whileInFlight, afterFirst, total: requests.length, second: requests[1].method });
        """
    )
    assert result == {
        "whileInFlight": {"requests": 1, "dirty": True, "status": "saving"},
        "afterFirst": {"status": "dirty", "savedRevision": 1, "dirty": False},
        "total": 2,
        "second": "PUT",
    }


def test_failed_save_toasts_once_and_retries_with_backoff():
    result = run_node(
        """
        state.draftId = 'draft-1';
        dp.persistDraft();
        await flush();
        reply(500, { detail: 'disk full' });
        await flush();
        const first = { status: status(), retry: state.persistRetryCount, toasts: toasts.length, error: state.persistErrorMessage };
        await advance(1999);
        const beforeRetry = requests.length;
        await advance(1);
        const afterRetry = requests.length;
        reply(500, { detail: 'disk full' });
        await flush();
        await advance(3999);
        const beforeSecondRetry = requests.length;
        await advance(1);
        out({ first, beforeRetry, afterRetry, retry: state.persistRetryCount, toasts, beforeSecondRetry, afterSecondRetry: requests.length });
        """
    )
    assert result == {
        "first": {
            "status": "error", "retry": 1, "toasts": 1,
            "error": "Draft autosave failed: disk full",
        },
        "beforeRetry": 1, "afterRetry": 2,
        "retry": 2,
        "toasts": [["Draft autosave failed: disk full", 7000]],
        "beforeSecondRetry": 2, "afterSecondRetry": 3,
    }


def test_server_413_pauses_autosave_without_retrying():
    result = run_node(
        """
        state.draftId = 'draft-1';
        dp.persistDraft();
        await flush();
        reply(413, { detail: 'Project is too large' });
        await flush();
        await advance(60000);
        out({ status: status(), requests: requests.length, toasts, timers: timers.length });
        """
    )
    assert result == {
        "status": "paused", "requests": 1,
        "toasts": [["Project is too large", 9000]], "timers": 0,
    }


def test_deleted_draft_row_is_recreated_with_a_post():
    result = run_node(
        """
        state.draftId = 'gone';
        dp.persistDraft();
        await flush();
        reply(404, {});
        await flush();
        reply(200, { id: 'draft-2' });
        await flush();
        out({ calls: requests.map(r => [r.method, r.url]), sameBody: requests[0].body === requests[1].body, draftId: state.draftId, status: status() });
        """
    )
    assert result == {
        "calls": [["PUT", "/api/editor-drafts/gone"], ["POST", "/api/editor-drafts"]],
        "sameBody": True, "draftId": "draft-2", "status": "saved",
    }


def test_late_response_from_a_previous_session_is_dropped():
    result = run_node(
        """
        dp.persistDraft();
        await flush();
        const staleInFlight = state.persistInFlight;
        openDocument();
        state.persistInFlight = 'new-session-lane';
        state.draftName = 'Second';
        reply(200, { id: 'stale-draft' });
        await staleInFlight;
        await flush();
        const afterSuccess = { draftId: state.draftId, savedRevision: state.savedRevision, inFlight: state.persistInFlight, anchor: sessionStorage.getItem('odysseus-gallery-active-editor-v1') };
        state.persistInFlight = null;
        const second = dp.persistDraft();
        await flush();
        openDocument();
        reply(500, { detail: 'late failure' });
        await second;
        await flush();
        out({ afterSuccess, toasts: toasts.length, retry: state.persistRetryCount, timers: timers.length });
        """
    )
    assert result == {
        "afterSuccess": {"draftId": None, "savedRevision": 0, "inFlight": "new-session-lane", "anchor": None},
        "toasts": 0, "retry": 0, "timers": 0,
    }


def test_saving_is_disabled_for_test_harnesses():
    result = run_node(
        """
        window.__geNoDraft = true;
        const flag = dp.draftSavingDisabled();
        dp.schedulePersist();
        await dp.persistDraft();
        await advance(5000);
        window.__geNoDraft = false;
        window.location = { search: '?x=1&nodraft=1' };
        const query = dp.draftSavingDisabled();
        dp.schedulePersist();
        await advance(5000);
        window.location = { search: '' };
        out({ flag, query, enabled: dp.draftSavingDisabled(), requests: requests.length });
        """
    )
    assert result == {"flag": True, "query": True, "enabled": False, "requests": 0}


def test_closed_or_empty_editor_never_saves():
    result = run_node(
        """
        state.layers = [];
        dp.schedulePersist();
        await dp.persistDraft();
        state.layers = [{ id: 'L1', name: 'Background', canvas: canvas('L1'), masks: [], effects: [] }];
        state.editorOpen = false;
        dp.schedulePersist();
        await dp.persistDraft();
        await advance(5000);
        out({ requests: requests.length });
        """
    )
    assert result == {"requests": 0}


def test_payload_is_byte_identical_to_the_document_codec_output():
    result = run_node(
        """
        const shared = canvas('SHARED', 2, 2);
        state.layers = [
          { id: 'L1', name: 'Background', canvas: canvas('L1'), masks: [{ id: 'm1', name: 'Mask', canvas: shared }], effects: [] },
          { id: 'L2', name: 'Copy', canvas: shared, masks: [], effects: [], kind: 'placed',
            placed: { sourceCanvas: canvas('SRC', 8, 6), sourceName: 'photo.png', matrix: [1, 0, 0, 1, 2, 3] } },
        ];
        state.layerGroups = [{ id: 'g1', name: 'Group', layerIds: ['L2'], masks: [{ id: 'gm', name: 'GM', canvas: canvas('GM') }] }];
        state.savedSelections = [{ id: 's1', name: 'Sel', canvas: canvas('SEL') }];
        state.layerOffsets = new Map([['L2', { x: 5, y: 7 }]]);
        state.imageId = 'img-9';
        state.draftName = 'My edit';
        dp.persistDraft();
        await flush();
        const body = requests[0].body;
        const parsed = JSON.parse(body);
        const expected = JSON.stringify(serializeEditorDocument(state));
        reply(200, { id: 'd' });
        await flush();
        out({
          identical: JSON.stringify(parsed.payload) === expected,
          keys: Object.keys(parsed),
          meta: [parsed.name, parsed.source_image_id, parsed.width, parsed.height, parsed.thumbnail],
          hasToken: body.includes('ODYSSEUS_CANVAS_TOKEN'),
        });
        """
    )
    assert result == {
        "identical": True,
        "keys": ["name", "source_image_id", "width", "height", "payload", "thumbnail"],
        "meta": ["My edit", "img-9", 4, 3, "data:image/jpeg;base64,THUMB"],
        "hasToken": False,
    }


def test_draft_reads_and_delete_use_the_editor_drafts_api():
    result = run_node(
        """
        const byId = dp.loadDraftById('a b');
        await flush();
        reply(200, { id: 'a b', payload: { layers: [] } });
        const loaded = await byId;
        const invalid = dp.loadDraftById('x');
        await flush();
        reply(200, { id: 'x', payload: {} });
        const rejected = await invalid;
        const forImage = dp.findDraftForImage('img-1');
        await flush();
        reply(200, { drafts: [{ id: 'other', source_image_id: 'img-2' }, { id: 'mine', source_image_id: 'img-1' }] });
        await flush();
        reply(200, { id: 'mine', payload: { layers: [{}] } });
        const found = await forImage;
        const del = dp.clearDraftServer('mine');
        await flush();
        reply(204, null);
        await del;
        const none = [await dp.loadDraftById(null), await dp.findDraftForImage(null), await dp.clearDraftServer(null)];
        out({ loaded: loaded.id, rejected, found: found.id, none, calls: requests.map(r => [r.method, r.url, r.credentials]) });
        """
    )
    assert result == {
        "loaded": "a b",
        "rejected": None,
        "found": "mine",
        "none": [None, None, None],
        "calls": [
            ["GET", "/api/editor-drafts/a%20b", "same-origin"],
            ["GET", "/api/editor-drafts/x", "same-origin"],
            ["GET", "/api/editor-drafts", "same-origin"],
            ["GET", "/api/editor-drafts/mine", "same-origin"],
            ["DELETE", "/api/editor-drafts/mine", "same-origin"],
        ],
    }


def test_session_anchor_is_written_only_while_open_and_cleared_on_request():
    result = run_node(
        """
        const key = 'odysseus-gallery-active-editor-v1';
        state.draftId = 'd1';
        state.imageUrl = '/u/a.png';
        dp.writeActiveEditorSession();
        const written = JSON.parse(sessionStorage.getItem(key));
        dp.clearActiveEditorSession();
        const cleared = sessionStorage.getItem(key);
        state.editorOpen = false;
        dp.writeActiveEditorSession();
        out({ written, cleared, closed: sessionStorage.getItem(key) });
        """
    )
    assert result == {
        "written": {
            "imageUrl": "/u/a.png", "imageId": None, "draftId": "d1",
            "draftName": "Untitled", "width": 4, "height": 3,
        },
        "cleared": None,
        "closed": None,
    }


def test_draft_status_normalises_labels_and_updates_the_save_button():
    result = run_node(
        """
        const seen = [];
        for (const [label, kind] of [['Saved', ''], ['Upload error', ''], ['Save paused', ''], ['Saving…', ''], ['Saving soon…', ''], ['', 'bogus'], ['', 'saving']]) {
          dp.setDraftStatus(label, kind);
          seen.push([statusEl.textContent, statusEl.dataset.state]);
        }
        state.persistErrorMessage = 'Draft autosave failed: x';
        dp.setDraftStatus('Save failed', 'error');
        out({ seen, title: saveBtn.title, aria: saveBtn.attrs['aria-label'], global: window.__geSetDraftStatus === undefined ? 'unset' : 'set' });
        """
    )
    assert result == {
        "seen": [
            ["Saved", "saved"], ["Upload error", "error"], ["Save paused", "paused"],
            ["Saving…", "saving"], ["Saving soon…", "pending"], ["Unsaved", "dirty"],
            ["Saving…", "saving"],
        ],
        "title": "Draft autosave failed: x",
        "aria": "Draft autosave failed: Save failed",
        "global": "unset",
    }
