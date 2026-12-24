/**
 * Server-backed draft autosave for the image editor: the debounced save
 * state machine (coalescing, retry with backoff, stale-session drop), the
 * draft payload and thumbnail encoders, the /api/editor-drafts reads and
 * delete, the draft status chip, and the sessionStorage anchor that lets
 * the Gallery reopen the edit after a refresh.
 *
 * Reads and writes the shared `state` store directly. The factory takes the
 * two things that still live in galleryEditor.js: `flatten` (thumbnail
 * source when no completed composite exists) and the `ui.js` module instance
 * used for toasts, passed in so this module does not import ui.js under a
 * second cache-busting URL.
 *
 * @param {{
 *   flatten:  () => HTMLCanvasElement,
 *   uiModule: { showToast: (message: string, ms?: number) => void } | null,
 * }} deps
 */
import { state } from './state.js';
import {
  EDITOR_PROJECT_MAX_BYTES as _EDITOR_PROJECT_MAX_BYTES,
  serializeEditorDocument as _serializeEditorDocument,
} from './document-codec.js';

// ────────── Persistent edit drafts (server-backed) ──────────
// The previous implementation keyed drafts by gallery image-id in
// localStorage; that meant blank-canvas sessions silently lost work and
// drafts couldn't roam between devices. We now hold a server-side draft
// row identified by a uuid (`state.draftId`) and PUT updates to it on a
// debounced timer. `state.imageId` (gallery id) is still tracked separately
// for "save back to the original photo" behaviour.
const PERSIST_DEBOUNCE_MS = 800;
const THUMB_MAX = 160;
const ACTIVE_EDITOR_SESSION_KEY = 'odysseus-gallery-active-editor-v1';

export function createDraftPersistence({ flatten, uiModule }) {
  // Keep just enough session metadata to reopen the editor after a browser
  // refresh. The actual layered document remains in the server-backed draft.
  function _writeActiveEditorSession() {
    if (!state.editorOpen) return;
    try {
      sessionStorage.setItem(ACTIVE_EDITOR_SESSION_KEY, JSON.stringify({
        imageUrl: state.imageUrl || null,
        imageId: state.imageId || null,
        draftId: state.draftId || null,
        draftName: state.draftName || 'Untitled',
        width: Number(state.imgWidth) || 0,
        height: Number(state.imgHeight) || 0,
      }));
    } catch (_) {}
  }

  function _setDraftStatus(label, stateName = '') {
    const el = document.getElementById('ge-draft-status');
    if (!el) return;
    const validStates = ['saved', 'dirty', 'pending', 'saving', 'error', 'paused'];
    let normalizedState = stateName;
    if (!validStates.includes(normalizedState)) {
      if (stateName === 'saved' || label === 'Saved') normalizedState = 'saved';
      else if (stateName === 'error' || /fail|error/i.test(label || '')) normalizedState = 'error';
      else if (stateName === 'paused' || /paused/i.test(label || '')) normalizedState = 'paused';
      else if (stateName === 'saving' || label === 'Saving…' || label === 'Saving...') normalizedState = 'saving';
      else if (stateName === 'pending' || /saving soon/i.test(label || '')) normalizedState = 'pending';
      else normalizedState = 'dirty';
    }
    const defaultLabels = {
      saved: 'Saved',
      dirty: 'Unsaved',
      pending: 'Saving soon…',
      saving: 'Saving…',
      error: 'Save failed',
      paused: 'Save paused',
    };
    const normalizedLabel = label || defaultLabels[normalizedState] || 'Unsaved';
    el.textContent = normalizedLabel;
    el.dataset.state = normalizedState;
    const iconHost = el.closest('#ge-save-menu-btn');
    const iconKind = (normalizedState === 'error' || normalizedState === 'paused')
      ? 'error'
      : (normalizedState === 'saved' ? 'saved' : 'dirty');
    // The icons are <svg>; SVGElement has no `hidden` property, so set the attribute.
    iconHost?.querySelectorAll('.ge-save-state-icon').forEach(icon => {
      icon.toggleAttribute('hidden', !icon.classList.contains(`ge-save-state-${iconKind}`));
    });
    const saveButton = document.getElementById('ge-save-menu-btn');
    if (saveButton) {
      if (normalizedState === 'error' || normalizedState === 'paused') {
        saveButton.title = state.persistErrorMessage || `Draft autosave failed: ${normalizedLabel}`;
        saveButton.setAttribute('aria-label', `Draft autosave failed: ${normalizedLabel}`);
      } else {
        saveButton.title = `Draft status: ${normalizedLabel}`;
        saveButton.setAttribute('aria-label', `Draft status: ${normalizedLabel}`);
      }
    }
  }

  function _clearActiveEditorSession() {
    try { sessionStorage.removeItem(ACTIVE_EDITOR_SESSION_KEY); } catch (_) {}
  }

  // Test harnesses must not accumulate recovery drafts in the user's Gallery.
  // Set window.__geNoDraft = true or open the page with ?nodraft=1 to disable
  // all draft persistence for the session.
  function _draftSavingDisabled() {
    try {
      if (typeof window !== 'undefined') {
        if (window.__geNoDraft) return true;
        const search = (window.location && window.location.search) || '';
        if (/(?:^|[?&])nodraft=1(?:&|$)/.test(search)) return true;
      }
    } catch (_) {}
    return false;
  }

  function _schedulePersist() {
    if (_draftSavingDisabled()) return;
    if (!state.editorOpen || !state.layers.length) return;
    if (state.persistTimer) { clearTimeout(state.persistTimer); state.persistTimer = null; }
    if (state.persistRetryTimer) { clearTimeout(state.persistRetryTimer); state.persistRetryTimer = null; }
    if (state.pendingStatusTimer) { clearTimeout(state.pendingStatusTimer); state.pendingStatusTimer = null; }
    // The first save establishes the recovery anchor. Start it immediately
    // when no server draft exists; subsequent edits can stay debounced.
    const delay = state.draftId ? PERSIST_DEBOUNCE_MS : 0;
    if (delay > 0) {
      state.pendingStatusTimer = setTimeout(() => {
        state.pendingStatusTimer = null;
        if (state.editorOpen) _setDraftStatus('Saving soon…', 'pending');
      }, Math.min(200, Math.floor(delay / 2)));
    } else {
      _setDraftStatus('Saving soon…', 'pending');
    }
    state.persistTimer = setTimeout(() => { state.persistTimer = null; _persistDraft(); }, delay);
  }

  function _serializationSnapshot(source, canvasProxy) {
    const groups = (source.layerGroups || []).map(group => ({
      ...group,
      masks: (group.masks || []).map(mask => ({ ...mask, canvas: canvasProxy(mask.canvas) })),
      effects: (group.effects || []).map(effect => ({
        ...effect,
        mask: effect.mask ? { ...effect.mask, canvas: canvasProxy(effect.mask.canvas) } : effect.mask,
      })),
    }));
    const layers = (source.layers || []).map(layer => ({
      ...layer,
      canvas: canvasProxy(layer.canvas),
      masks: (layer.masks || []).map(mask => ({ ...mask, canvas: canvasProxy(mask.canvas) })),
      effects: (layer.effects || []).map(effect => ({
        ...effect,
        mask: effect.mask ? { ...effect.mask, canvas: canvasProxy(effect.mask.canvas) } : effect.mask,
      })),
      placed: layer.placed ? { ...layer.placed, sourceCanvas: canvasProxy(layer.placed.sourceCanvas) } : layer.placed,
    }));
    return {
      ...source,
      savedSelections: (source.savedSelections || []).map(selection => ({
        ...selection,
        canvas: canvasProxy(selection.canvas),
      })),
      layerGroups: groups,
      layers,
    };
  }

  function _replaceSerializationTokens(value, replacements) {
    if (typeof value === 'string') return replacements.get(value) || value;
    if (Array.isArray(value)) return value.map(item => _replaceSerializationTokens(item, replacements));
    if (!value || typeof value !== 'object') return value;
    return Object.fromEntries(Object.entries(value).map(([key, item]) => [
      key,
      _replaceSerializationTokens(item, replacements),
    ]));
  }

  function _readBlobAsDataUrl(blob) {
    return new Promise(resolve => {
      if (!blob) { resolve(null); return; }
      const reader = new FileReader();
      reader.onload = () => resolve(typeof reader.result === 'string' ? reader.result : null);
      reader.onerror = () => resolve(null);
      reader.readAsDataURL(blob);
    });
  }

  async function _encodeSerializedCanvases(canvases) {
    const fallback = () => canvases.map(canvas => {
      try { return canvas?.toDataURL?.('image/png') || null; } catch { return null; }
    });
    if (!canvases.length || typeof Worker === 'undefined' || typeof OffscreenCanvas === 'undefined'
        || typeof createImageBitmap !== 'function') return fallback();
    const bitmaps = [];
    try {
      for (const canvas of canvases) bitmaps.push(canvas ? await createImageBitmap(canvas) : null);
    } catch {
      for (const bitmap of bitmaps) bitmap?.close?.();
      return fallback();
    }
    return new Promise(resolve => {
      const worker = new Worker(new URL('./serialization-worker.js', import.meta.url), { type: 'module' });
      let settled = false;
      const finish = value => {
        if (settled) return;
        settled = true;
        worker.terminate();
        resolve(value);
      };
      worker.onmessage = async event => {
        const { blobs, error } = event.data || {};
        if (error || !Array.isArray(blobs)) { finish(fallback()); return; }
        finish(await Promise.all(blobs.map(_readBlobAsDataUrl)));
      };
      worker.onerror = () => finish(fallback());
      worker.postMessage({ bitmaps }, bitmaps.filter(Boolean));
    });
  }

  async function _buildDraftPayloadAsync() {
    const canvases = [];
    const tokens = new Map();
    const canvasProxy = canvas => {
      if (!canvas || typeof canvas.toDataURL !== 'function') return canvas;
      let index = canvases.indexOf(canvas);
      if (index < 0) {
        index = canvases.length;
        canvases.push(canvas);
      }
      const token = `data:image/png;base64,ODYSSEUS_CANVAS_TOKEN_${index}`;
      tokens.set(canvas, token);
      return { width: canvas.width, height: canvas.height, toDataURL: () => token };
    };
    const snapshot = _serializationSnapshot(state, canvasProxy);
    const payload = _serializeEditorDocument(snapshot);
    const encoded = await _encodeSerializedCanvases(canvases);
    const replacements = new Map(encoded.map((value, index) => [
      tokens.get(canvases[index]), value || tokens.get(canvases[index]),
    ]));
    return _replaceSerializationTokens(payload, replacements);
  }

  function _buildThumbnail() {
    return _buildThumbnailFromSource(
      state.documentRenderReady && state.documentCompositeCanvas
        ? state.documentCompositeCanvas
        : flatten(),
    );
  }

  function _buildThumbnailFromSource(source) {
    try {
      const scale = Math.min(1, THUMB_MAX / Math.max(source.width, source.height));
      const canvas = document.createElement('canvas');
      canvas.width = Math.max(1, Math.round(source.width * scale));
      canvas.height = Math.max(1, Math.round(source.height * scale));
      canvas.getContext('2d').drawImage(source, 0, 0, canvas.width, canvas.height);
      return canvas.toDataURL('image/jpeg', 0.6);
    } catch {
      return null;
    }
  }

  async function _buildThumbnailAsync() {
    let source;
    try {
      source = state.documentRenderReady && state.documentCompositeCanvas
        ? state.documentCompositeCanvas
        : flatten();
    } catch {
      return null;
    }
    if (!source || typeof Worker === 'undefined' || typeof OffscreenCanvas === 'undefined'
        || typeof createImageBitmap !== 'function') {
      return _buildThumbnailFromSource(source);
    }
    let bitmap;
    try {
      bitmap = await createImageBitmap(source);
    } catch {
      return _buildThumbnailFromSource(source);
    }
    return new Promise(resolve => {
      const worker = new Worker(new URL('./thumbnail-worker.js', import.meta.url), { type: 'module' });
      let settled = false;
      const finish = value => {
        if (settled) return;
        settled = true;
        worker.terminate();
        resolve(value);
      };
      worker.onmessage = event => {
        const { blob, error } = event.data || {};
        if (error || !blob) {
          finish(_buildThumbnailFromSource(source));
          return;
        }
        const reader = new FileReader();
        reader.onload = () => finish(typeof reader.result === 'string' ? reader.result : null);
        reader.onerror = () => finish(_buildThumbnailFromSource(source));
        reader.readAsDataURL(blob);
      };
      worker.onerror = () => finish(_buildThumbnailFromSource(source));
      worker.postMessage({ bitmap, maxDim: THUMB_MAX, quality: 0.6 }, [bitmap]);
    });
  }

  async function _persistDraft() {
    if (_draftSavingDisabled()) return;
    if (!state.editorOpen || !state.layers.length) return;
    // Coalesce concurrent saves — if one's already in-flight, mark dirty
    // and let the running call kick off another when it returns.
    if (state.persistInFlight) { state.persistDirty = true; _setDraftStatus('Saving…', 'saving'); return; }
    const currentRevision = state.documentRevision || 0;
    state.persistingRevision = currentRevision;
    const sessionToken = state.editorSessionToken;
    const draftIdAtStart = state.draftId || null;
    const draftNameAtStart = state.draftName || 'Untitled';
    const sourceImageIdAtStart = state.imageId || null;
    const widthAtStart = state.imgWidth;
    const heightAtStart = state.imgHeight;
    const isCurrentSession = () => state.editorOpen && state.editorSessionToken === sessionToken;
    _setDraftStatus('Saving…', 'saving');
    // Reserve the in-flight slot before thumbnail encoding yields. This keeps
    // a second edit from starting a competing save while the worker is busy.
    const doSave = async () => {
      // Start both captures before either one yields. Close-time cleanup can
      // clear editor state while workers are active, so each operation must
      // retain its own source snapshot rather than reading state sequentially.
      const payloadPromise = _buildDraftPayloadAsync();
      const thumbnailPromise = _buildThumbnailAsync();
      const [payload, thumbnail] = await Promise.all([payloadPromise, thumbnailPromise]);
      const body = {
        name: draftNameAtStart,
        source_image_id: sourceImageIdAtStart,
        width: widthAtStart,
        height: heightAtStart,
        payload,
        thumbnail,
      };
      const serializedBody = JSON.stringify(body);
      if (serializedBody.length > _EDITOR_PROJECT_MAX_BYTES) {
        _setDraftStatus('Save paused', 'error');
        const err = new Error('Draft autosave paused: this layered document exceeds the 256 MB safety limit. Export or flatten a copy before closing.');
        err.status = 413;
        throw err;
      }
      const responseError = async (res, method) => {
        let detail = '';
        try { detail = (await res.json())?.detail || ''; } catch {}
        const error = new Error(detail || `${method} failed: ${res.status}`);
        error.status = res.status;
        return error;
      };
      const doRequest = async () => {
        if (draftIdAtStart) {
          const res = await fetch(`/api/editor-drafts/${encodeURIComponent(draftIdAtStart)}`, {
            method: 'PUT', credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: serializedBody,
          });
          // 404 means our row was deleted while editing — fall through to
          // create a fresh one so the user doesn't lose work.
          if (res.status === 404) {
            return fetch('/api/editor-drafts', {
              method: 'POST', credentials: 'same-origin',
              headers: { 'Content-Type': 'application/json' },
              body: serializedBody,
            }).then(async created => {
              if (!created.ok) throw await responseError(created, 'POST');
              return created.json();
            });
          }
          if (!res.ok) throw await responseError(res, 'PUT');
          return res.json();
        }
        const res = await fetch('/api/editor-drafts', {
          method: 'POST', credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json' },
          body: serializedBody,
        });
        if (!res.ok) throw await responseError(res, 'POST');
        return res.json();
      };
      return doRequest();
    };
    const savePromise = doSave();
    state.persistInFlight = savePromise
      .then((out) => {
        if (!isCurrentSession()) return;
        state.savedRevision = Math.max(state.savedRevision || 0, currentRevision);
        state.persistRetryCount = 0;
        if (out && out.id) {
          state.draftId = out.id;
          _writeActiveEditorSession();
        }
        state.persistErrorMessage = null;
        if ((state.documentRevision || 0) > state.savedRevision || state.persistDirty) {
          state.persistDirty = true;
          _setDraftStatus('Unsaved', 'dirty');
        } else {
          _setDraftStatus('Saved', 'saved');
        }
        if (state.persistDirty) {
          state.persistDirty = false;
          _schedulePersist();
        }
      })
      .catch((e) => {
        console.warn('[ge] draft save failed', e);
        if (!isCurrentSession()) return;
        state.persistDirty = true;
        const isPaused = e?.status === 413;
        const message = isPaused
          ? (e?.message || 'Draft autosave paused: the document exceeds the configured storage limit.')
          : `Draft autosave failed: ${e?.message || 'server error'}`;
        if (state.persistErrorMessage !== message && uiModule) uiModule.showToast(message, isPaused ? 9000 : 7000);
        state.persistErrorMessage = message;
        _setDraftStatus(isPaused ? 'Save paused' : 'Save failed', isPaused ? 'paused' : 'error');
        if (!isPaused && state.editorOpen) {
          state.persistRetryCount = Math.min((state.persistRetryCount || 0) + 1, 5);
          const retryDelay = Math.min(1000 * Math.pow(2, state.persistRetryCount), 15000);
          if (state.persistRetryTimer) clearTimeout(state.persistRetryTimer);
          state.persistRetryTimer = setTimeout(() => {
            state.persistRetryTimer = null;
            if (state.editorOpen && (state.persistDirty || (state.documentRevision || 0) > (state.savedRevision || 0))) {
              _persistDraft();
            }
          }, retryDelay);
        }
      })
      .finally(() => {
        if (isCurrentSession()) state.persistInFlight = null;
      });
    return state.persistInFlight;
  }

  async function _loadDraftById(draftId) {
    if (!draftId) return null;
    try {
      const res = await fetch(`/api/editor-drafts/${encodeURIComponent(draftId)}`, {
        credentials: 'same-origin',
      });
      if (!res.ok) return null;
      const out = await res.json();
      if (!out || !out.payload || !Array.isArray(out.payload.layers)) return null;
      return out;
    } catch (_) {
      return null;
    }
  }

  async function _findDraftForImage(imageId) {
    if (!imageId) return null;
    try {
      const res = await fetch('/api/editor-drafts', { credentials: 'same-origin' });
      if (!res.ok) return null;
      const out = await res.json();
      const match = (out.drafts || []).find(d => d.source_image_id === imageId);
      if (!match) return null;
      return _loadDraftById(match.id);
    } catch (_) {
      return null;
    }
  }

  async function _clearDraftServer(draftId) {
    if (!draftId) return;
    try {
      await fetch(`/api/editor-drafts/${encodeURIComponent(draftId)}`, {
        method: 'DELETE', credentials: 'same-origin',
      });
    } catch (_) { /* best-effort */ }
  }

  return {
    schedulePersist: _schedulePersist,
    persistDraft: _persistDraft,
    setDraftStatus: _setDraftStatus,
    draftSavingDisabled: _draftSavingDisabled,
    loadDraftById: _loadDraftById,
    findDraftForImage: _findDraftForImage,
    clearDraftServer: _clearDraftServer,
    writeActiveEditorSession: _writeActiveEditorSession,
    clearActiveEditorSession: _clearActiveEditorSession,
  };
}
