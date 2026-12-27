// frontend/src/features/documents/ui/library/documentActions.js
/**
 * Document Library: single-document actions: export serialization,
 * open in editor/session, clone/import to current or new session,
 * disk file import, archive/restore, and single-card delete.
 */

import {
  ensureXLSX,
  readFileContent,
  EXT_TO_LANG,
  SPREADSHEET_EXTENSIONS,
} from '../fileProcessing.js';

export const DOCUMENT_EXPORT_EXT_MAP = Object.freeze({
  javascript: '.js',
  python: '.py',
  html: '.html',
  svg: '.svg',
  css: '.css',
  markdown: '.md',
  json: '.json',
  yaml: '.yml',
  bash: '.sh',
  sql: '.sql',
  rust: '.rs',
  go: '.go',
  java: '.java',
  c: '.c',
  cpp: '.cpp',
  typescript: '.ts',
  ruby: '.rb',
  php: '.php',
  text: '.txt',
  xml: '.xml',
  toml: '.toml',
  ini: '.ini',
});

export function isEmailDocument(doc) {
  return String(doc?.language || '').toLowerCase() === 'email';
}

export function documentExport(doc, extMap = DOCUMENT_EXPORT_EXT_MAP, format = 'original') {
  const email = isEmailDocument(doc);
  const requestedFormat = String(format || 'original').toLowerCase();
  const forcedMarkdown = requestedFormat === 'markdown' || requestedFormat === 'md';
  const forcedText = requestedFormat === 'text' || requestedFormat === 'txt';
  const ext = forcedMarkdown ? '.md' : forcedText ? '.txt'
    : email ? '.eml' : (extMap[doc?.language] || '.txt');
  const title = String(doc?.title || 'document').trim() || 'document';
  const filename = title.toLowerCase().endsWith(ext) ? title : title + ext;
  // Email drafts use an internal header/body separator for the editor. Turn it
  // into the blank line required by RFC 5322 when exporting as .eml.
  const content = email && !forcedMarkdown && !forcedText
    ? String(doc?.current_content || '').replace(/\r?\n---\r?\n/, '\r\n\r\n')
    : String(doc?.current_content || '');
  return {
    filename,
    content,
    type: forcedMarkdown ? 'text/markdown;charset=utf-8'
      : email && !forcedText ? 'message/rfc822' : 'text/plain;charset=utf-8',
  };
}

export function createDocumentActions(deps) {
  const {
    getApiBase,
    getDocs,
    isOpen,
    loadDocument,
    prepareDocumentOpen,
    switchToDoc,
    openPanel,
    addDocToTabs,
    syncDocIndicator,
    closeLibrary,
    sessionModule,
    uiModule,
  } = deps;

  function _apiBase() {
    return typeof getApiBase === 'function' ? getApiBase() : '';
  }

  async function exportDocumentFile(doc, format = 'original') {
    try {
      const res = await fetch(`${_apiBase()}/api/document/${doc.id}`);
      if (!res.ok) throw new Error('Failed');
      const full = await res.json();
      const exported = documentExport(full, DOCUMENT_EXPORT_EXT_MAP, format);
      const blob = new Blob([exported.content], { type: exported.type });
      const a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      a.download = exported.filename;
      a.click();
      URL.revokeObjectURL(a.href);
    } catch {
      if (uiModule) uiModule.showError('Failed to export document');
    }
  }

  async function openDocument(doc) {
    prepareDocumentOpen?.(doc.session_id);
    closeLibrary();
    // Orphaned doc (session deleted): just open in editor without switching session
    if (!doc.session_id) {
      await loadDocument(doc.id);
      return;
    }
    const currentSessionId = sessionModule && sessionModule.getCurrentSessionId();
    if (doc.session_id !== currentSessionId) {
      await sessionModule.selectSession(doc.session_id);
    }
    await loadDocument(doc.id);
  }

  async function openInSession(doc) {
    if (!doc.session_id) return;
    prepareDocumentOpen?.(doc.session_id);
    closeLibrary();

    const currentSessionId = sessionModule && sessionModule.getCurrentSessionId();
    if (doc.session_id !== currentSessionId) {
      await sessionModule.selectSession(doc.session_id);
    }

    // Explicit loads also restore a minimized editor. Checking only isOpen here
    // left mobile documents switched behind their bottom dock chip because a
    // minimized panel intentionally keeps the document module alive.
    await loadDocument(doc.id);
    syncDocIndicator();
  }

  async function importDocument(doc, { newSession = false } = {}) {
    let sessionId = newSession ? null : (sessionModule && sessionModule.getCurrentSessionId());
    if (!sessionId) {
      // "Open here" may target an already prepared new chat. "Open in new
      // chat" always creates a distinct session, even when a chat is active.
      if (!newSession && sessionModule && sessionModule.hasPendingChat && sessionModule.hasPendingChat()) {
        const ok = await sessionModule.materializePendingSession();
        if (ok) sessionId = sessionModule.getCurrentSessionId();
      }
      if (!sessionId) {
        const curModel = sessionModule?.getCurrentModel ? sessionModule.getCurrentModel() : null;
        const sessions = sessionModule ? sessionModule.getSessions() : [];
        const currentId = sessionModule?.getCurrentSessionId ? sessionModule.getCurrentSessionId() : null;
        const current = sessions.find(s => s.id === currentId);
        const withModel = sessions.filter(s => s.endpoint_url && s.model);
        const match = (current?.endpoint_url && current?.model ? current : null)
          || (curModel && withModel.find(s => s.model === curModel))
          || withModel[0];
        if (match) {
          sessionModule.createDirectChat(match.endpoint_url, match.model, match.endpoint_id);
          const ok = await sessionModule.materializePendingSession();
          if (ok) sessionId = sessionModule.getCurrentSessionId();
        }
      }
      if (!sessionId) {
        if (uiModule) uiModule.showError('Could not create a session');
        return;
      }
    }
    try {
      const srcRes = await fetch(`${_apiBase()}/api/document/${doc.id}`);
      if (!srcRes.ok) throw new Error('Failed to fetch document');
      const src = await srcRes.json();

      let baseTitle = src.title || doc.title || 'Untitled';
      const existingTitles = new Set();
      const docs = getDocs();
      for (const [, d] of docs) {
        if (d.sessionId === sessionId && d.title) existingTitles.add(d.title);
      }
      if (existingTitles.has(baseTitle)) {
        const root = baseTitle.replace(/\s*\(\d+\)$/, '');
        let n = 2;
        while (existingTitles.has(root + ' (' + n + ')')) n++;
        baseTitle = root + ' (' + n + ')';
      }

      const res = await fetch(`${_apiBase()}/api/document`, {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          session_id: sessionId,
          title: baseTitle,
          language: src.language || doc.language || 'markdown',
          content: src.current_content || '',
        }),
      });
      if (!res.ok) throw new Error('Failed to create document');
      const created = await res.json();
      closeLibrary();
      addDocToTabs(created, sessionId);
      if (!isOpen()) openPanel();

      switchToDoc(created.id);
      syncDocIndicator();
      if (uiModule) uiModule.showToast(newSession ? 'Document opened in new chat' : 'Document opened here');
    } catch (e) {
      console.error('Failed to import document:', e);
      if (uiModule) uiModule.showError('Failed to import document');
    }
  }

  async function importFiles(fileList, onComplete) {
    let imported = 0;
    let failed = 0;
    let firstErr = '';

    for (const file of fileList) {
      try {
        const name = file.name;
        const dotIdx = name.lastIndexOf('.');
        const ext = dotIdx >= 0 ? name.slice(dotIdx).toLowerCase() : '';
        const baseTitle = dotIdx > 0 ? name.slice(0, dotIdx) : name;
        const language = EXT_TO_LANG[ext] !== undefined ? EXT_TO_LANG[ext] : null;

        const isSpreadsheet = SPREADSHEET_EXTENSIONS.includes(ext);
        const isPdf = ext === '.pdf';
        const isDocx = ext === '.docx';

        if (isPdf) {
          const fd = new FormData();
          fd.append('file', file);
          const res = await fetch(`${_apiBase()}/api/documents/import-pdf`, {
            method: 'POST',
            body: fd,
          });
          if (!res.ok) {
            let errDetail = `HTTP ${res.status}`;
            try { const j = await res.json(); errDetail = j.detail || j.error || errDetail; } catch {}
            throw new Error('PDF import failed: ' + errDetail);
          }
          imported++;
          continue;
        }

        if (isDocx) {
          const fd = new FormData();
          fd.append('file', file);
          const res = await fetch(`${_apiBase()}/api/documents/import-docx`, {
            method: 'POST',
            body: fd,
          });
          if (!res.ok) {
            let errDetail = `HTTP ${res.status}`;
            try { const j = await res.json(); errDetail = j.detail || j.error || errDetail; } catch {}
            throw new Error('DOCX import failed: ' + errDetail);
          }
          imported++;
          continue;
        }

        if (isSpreadsheet) {
          await ensureXLSX();
          const buf = await file.arrayBuffer();
          const wb = window.XLSX.read(buf, { type: 'array' });
          for (const sheetName of wb.SheetNames) {
            const csv = window.XLSX.utils.sheet_to_csv(wb.Sheets[sheetName]);
            if (!csv.trim()) continue;
            const sheetTitle = wb.SheetNames.length > 1
              ? `${baseTitle} - ${sheetName}` : baseTitle;
            const res = await fetch(`${_apiBase()}/api/document`, {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ title: sheetTitle, language: 'csv', content: csv }),
            });
            if (!res.ok) throw new Error('Server error');
          }
          imported++;
        } else {
          const content = await readFileContent(file);
          const res = await fetch(`${_apiBase()}/api/document`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ title: baseTitle, language, content }),
          });
          if (!res.ok) throw new Error('Server error');
          imported++;
        }
      } catch (e) {
        console.error('Failed to import file:', file.name, e);
        if (!firstErr) firstErr = (e && e.message) || String(e);
        failed++;
      }
    }

    const msg = `Imported ${imported} file${imported !== 1 ? 's' : ''}` +
      (failed ? `, ${failed} failed${firstErr ? ' — ' + firstErr : ''}` : '');
    if (failed && uiModule) uiModule.showError(msg);
    else if (uiModule) uiModule.showToast(msg);
    if (onComplete) await onComplete();
  }

  async function archiveSingle(docId, toArchived, onRemoved) {
    try {
      const res = await fetch(`${_apiBase()}/api/document/${docId}/archive?archived=${toArchived}`, {
        method: 'POST',
        credentials: 'same-origin',
      });
      if (!res.ok) throw new Error('failed');
      onRemoved?.(docId);
      if (uiModule) uiModule.showToast(toArchived ? 'Archived' : 'Restored');
    } catch {
      if (uiModule) uiModule.showError('Failed to ' + (toArchived ? 'archive' : 'restore'));
    }
  }

  async function deleteSingle(docId, card, onRemoved) {
    if (uiModule && uiModule.styledConfirm) {
      const ok = await uiModule.styledConfirm('Delete this document?', { confirmText: 'Delete', danger: true });
      if (!ok) return;
    } else if (!confirm('Delete this document?')) {
      return;
    }
    try {
      const res = await fetch(`${_apiBase()}/api/document/${docId}`, {
        method: 'DELETE',
        credentials: 'same-origin',
      });
      if (!res.ok) {
        let detail = `HTTP ${res.status}`;
        try { const j = await res.json(); if (j?.detail) detail = j.detail; } catch {}
        throw new Error(detail);
      }
      if (card) {
        card.classList.add('doclib-card-deleting');
        card.addEventListener('transitionend', () => card.remove(), { once: true });
        setTimeout(() => { if (card.parentElement) card.remove(); }, 400);
      }
      onRemoved?.(docId);
      if (uiModule) uiModule.showToast('Document deleted');
    } catch (e) {
      if (uiModule) uiModule.showError(`Failed to delete document: ${e.message || e}`);
    }
  }

  return {
    exportDocumentFile,
    openDocument,
    openInSession,
    importDocument,
    importFiles,
    archiveSingle,
    deleteSingle,
  };
}
