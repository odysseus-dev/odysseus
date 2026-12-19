/**
 * Document tabs of the image editor, rendered in the Gallery tab bar: one tab
 * per open document, switching, closing and the "+" tab. Also wraps
 * `window.geEditorControl.invoke` so document ops refresh the tabs.
 *
 * Reads the shared `state` store directly. The list of open documents stays
 * with the coordinator and comes in by reference. Closing the active tab has to
 * hold back the next document snapshot, through `_setSuppressDocSync`.
 */
import { state } from './state.js';

export function wireDocumentTabs({
  _openDocuments,
  _promptCanvasSize,
  _syncActiveDocument,
  _setSuppressDocSync,
}) {
  // ── Multi-document tabs, rendered in the GALLERY tab bar ──────────────────
  // The active document is the primary #gallery-editor-tab; every other open
  // document renders as an extra "Edit: <name>" tab beside it (plus a "+" to
  // spawn a new one). Switching/closing drives the document.* control ops.
  const _renderEditorDocTabs = () => {
    try {
      if (!state.editorOpen) return;
      _syncActiveDocument();
      const activeId = state.documentId;
      const activeDoc = _openDocuments.find((d) => d.id === activeId);
      const primary = document.getElementById('gallery-editor-tab');
      if (primary) {
        const lbl = primary.querySelector('.gallery-tab-label');
        const nm = (activeDoc && activeDoc.name) || state.draftName || 'Untitled';
        if (lbl) lbl.textContent = 'Edit: ' + (nm.length > 24 ? nm.slice(0, 22) + '…' : nm);
        primary.dataset.docId = activeId || '';
      }
      const extra = document.getElementById('gallery-editor-tabs-extra');
      if (!extra) return;
      extra.innerHTML = '';
      const makeTab = (doc) => {
        const b = document.createElement('button');
        b.type = 'button';
        b.className = 'gallery-tab';
        b.dataset.tab = 'editor';
        b.dataset.docId = doc.id;
        b.innerHTML = '<span class="gallery-tab-label"></span><span class="gallery-tab-close" title="Close tab" aria-label="Close tab">×</span>';
        b.querySelector('.gallery-tab-label').textContent = 'Edit: ' + (String(doc.name || 'Untitled').slice(0, 24));
        b.addEventListener('click', (e) => {
          if (e.target.closest('.gallery-tab-close')) return;
          window.geEditorControl?.invoke('document.switch', { id: doc.id });
        });
        b.querySelector('.gallery-tab-close').addEventListener('click', (e) => {
          e.stopPropagation();
          _closeEditorDoc(doc.id);
        });
        return b;
      };
      for (const d of _openDocuments) {
        if (d.id === activeId) continue;
        extra.appendChild(makeTab(d));
      }
      const plus = document.createElement('button');
      plus.type = 'button';
      plus.className = 'gallery-tab gallery-tab-new';
      plus.title = 'New edit tab';
      plus.setAttribute('aria-label', 'New edit tab');
      plus.textContent = '+';
      // Ask for the canvas size with the same dialog as File ▸ New Image, so a
      // new tab never silently replaces the current document's resolution.
      plus.addEventListener('click', async () => {
        const size = await _promptCanvasSize({
          title: 'New edit',
          okLabel: 'Create',
          initialW: 1920,
          initialH: 1080,
          showUnits: true,
          showPresets: true,
        });
        if (!size || !(size.w > 0) || !(size.h > 0)) return;
        window.geEditorControl?.invoke('document.create', { width: size.w, height: size.h, name: 'Untitled' });
      });
      extra.appendChild(plus);
    } catch (_) {}
  };
  const _closeEditorDoc = (id) => {
    try {
      const idx = _openDocuments.findIndex((d) => d.id === id);
      if (idx < 0) return;
      _openDocuments.splice(idx, 1);
      if (!_openDocuments.length) {
        window.__galleryAllowCloseEditor = true;
        try { window.geGalleryCloseEditor?.(); } catch (_) {}
        window.__galleryAllowCloseEditor = false;
        return;
      }
      if (state.documentId === id) {
        const next = _openDocuments[Math.max(0, idx - 1)];
        if (next) {
          state.documentId = next.id;
          _setSuppressDocSync(true);
          Promise.resolve(window.geEditorControl?.invoke('document.switch', { id: next.id }))
            .finally(() => { _setSuppressDocSync(false); });
        }
      } else {
        _renderEditorDocTabs();
      }
    } catch (_) {}
  };
  if (typeof window !== 'undefined') {
    window.geEditorDocTabs = _renderEditorDocTabs;
    // The primary Edit tab's × first tries to close just the active document
    // when several are open; the gallery keeps its close-the-editor behaviour
    // for the last one.
    window.geEditorCloseActiveDocument = () => {
      if (_openDocuments.length <= 1) return false;
      _closeEditorDoc(state.documentId);
      return true;
    };
    if (window.geEditorControl && !window.geEditorControl.__docTabsPatched) {
      const _origInvoke = window.geEditorControl.invoke.bind(window.geEditorControl);
      window.geEditorControl.invoke = async (op, params) => {
        const r = await _origInvoke(op, params);
        if (typeof op === 'string' && op.indexOf('document.') === 0) { try { _renderEditorDocTabs(); } catch (_) {} }
        return r;
      };
      window.geEditorControl.__docTabsPatched = true;
    }
  }
}
