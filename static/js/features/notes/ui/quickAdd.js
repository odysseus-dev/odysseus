/** Quick-add bar and the inline (full-screen on mobile) note editor. */
import { itemsToMarkdown, parseTaskLines } from '../domain/markdownTasks.js';

export function createQuickAdd({
  openPanel,
  state,
  createNote,
  createSession,
  canEditNote,
  onNoteSaved,
  onNoteReloaded,
  openFullNote,
  getDrawing,
  getColors,
  archiveNote,
  deleteNote,
  duplicateNote,
  getReminderPicker,
  uploadFile,
  uiModule,
}) {
  const _uid = () => Math.random().toString(36).slice(2, 10);

  function _openInlineForm(initialType = 'note', initialText = '', editNote = null) {
    const isMobileView = document.body.classList.contains('notes-mobile-mode')
      || ('ontouchstart' in window && window.innerWidth <= 768);
    const body = document.querySelector('#notes-pane .notes-pane-body')
      || document.querySelector('.notes-pane-body')
      || (isMobileView ? document.body : null);
    if (!body) return null;
    document.getElementById('notes-first-open-hint')?.remove();
    body.querySelectorAll('.note-form.note-form-new').forEach(el => el.remove());

    const typeOf = t => t === 'todo' || t === 'checklist' ? 'todo' : t === 'draw' ? 'draw' : 'note';
    let currentType = typeOf(editNote?.note_type || initialType);
    const note = editNote || null;
    const isReadOnly = !!(note && canEditNote && !canEditNote(note));
    let noteText = '';
    let todoRows = [];
    let baseTodoContent = '';
    const formatTaskLine = (item, bullet = '-', ws = null) => {
      const indent = Math.min(3, Math.max(0, Math.trunc(Number(item.indent) || 0)));
      const text = String(item.text || '').split(/\s+/).filter(Boolean).join(' ');
      return `${ws ?? '  '.repeat(indent)}${bullet} [${item.done ? 'x' : ' '}] ${text}`;
    };
    const loadTodoRowsFromContent = (content) => {
      const raw = String(content || '');
      const parsed = parseTaskLines(raw);
      if (parsed.length) {
        return {
          baseContent: raw,
          rows: parsed.map(item => ({
            id: _uid(),
            text: String(item.text || ''),
            done: !!item.done,
            indent: Number(item.indent) || 0,
            srcLine: item.line,
          })),
        };
      }
      return {
        baseContent: '',
        rows: raw.split('\n')
          .map(line => line.replace(/^\s*[-*]\s*(?:\[[ xX]\]\s*)?/, '').trim())
          .filter(Boolean)
          .map(text => ({ id: _uid(), text, done: false, indent: 0, srcLine: null })),
      };
    };
    const loadTodoRowsFromNote = (srcNote) => {
      const rawContent = String(srcNote?.content || '');
      const parsed = parseTaskLines(rawContent);
      if (parsed.length) {
        return {
          baseContent: rawContent,
          rows: parsed.map(item => ({
            id: _uid(),
            text: String(item.text || ''),
            done: !!item.done,
            indent: Number(item.indent) || 0,
            srcLine: item.line,
          })),
        };
      }
      const items = Array.isArray(srcNote?.items) ? srcNote.items : [];
      if (items.length) {
        return {
          baseContent: '',
          rows: items.map(item => ({
            id: _uid(),
            text: String(item?.text ?? item ?? ''),
            done: !!item?.done,
            indent: Number(item?.indent) || 0,
            srcLine: null,
          })),
        };
      }
      return loadTodoRowsFromContent(rawContent);
    };
    const serializeTodoContent = (baseContent, rows) => {
      const validRows = rows
        .map(r => ({
          text: String(r.text || '').trim(),
          done: !!r.done,
          indent: Number(r.indent) || 0,
          srcLine: Number.isInteger(r.srcLine) ? r.srcLine : null,
        }))
        .filter(r => r.text);
      if (!baseContent) return itemsToMarkdown(validRows);
      const origTasks = parseTaskLines(baseContent);
      if (!origTasks.length) return itemsToMarkdown(validRows);

      const rawLines = String(baseContent).replace(/\r\n/g, '\n').split('\n');
      const hadTrailingNewline = rawLines.length > 0 && rawLines[rawLines.length - 1] === '';
      if (hadTrailingNewline) rawLines.pop();

      const origByLine = new Map(origTasks.map(t => [t.line, t]));
      const firstTaskLine = origTasks[0].line;
      const leadingNew = [];
      const afterLine = new Map();
      const survivingByLine = new Map();
      let lastAnchor = null;

      for (const row of validRows) {
        if (row.srcLine !== null && origByLine.has(row.srcLine)) {
          survivingByLine.set(row.srcLine, row);
          lastAnchor = row.srcLine;
        } else if (lastAnchor === null) {
          leadingNew.push(row);
        } else {
          if (!afterLine.has(lastAnchor)) afterLine.set(lastAnchor, []);
          afterLine.get(lastAnchor).push(row);
        }
      }

      const out = [];
      let insertedLeading = false;
      for (let lineno = 0; lineno < rawLines.length; lineno++) {
        if (lineno === firstTaskLine && leadingNew.length) {
          for (const nr of leadingNew) out.push(formatTaskLine(nr));
          insertedLeading = true;
        }
        const orig = origByLine.get(lineno);
        if (!orig) {
          out.push(rawLines[lineno]);
          continue;
        }
        const row = survivingByLine.get(lineno);
        if (row) {
          const sameText = row.text === orig.text;
          const sameDone = row.done === orig.done;
          const sameIndent = row.indent === orig.indent;
          if (sameText && sameDone && sameIndent) {
            out.push(rawLines[lineno]);
          } else {
            const m = /^([ \t]*)([-*+])/.exec(rawLines[lineno]);
            const bullet = m ? m[2] : '-';
            const ws = sameIndent && m ? m[1] : null;
            out.push(formatTaskLine(row, bullet, ws));
          }
        }
        const extra = afterLine.get(lineno);
        if (extra) {
          for (const nr of extra) out.push(formatTaskLine(nr));
        }
      }
      if (!insertedLeading && leadingNew.length) {
        for (const nr of leadingNew) out.push(formatTaskLine(nr));
      }
      const joined = out.join('\n');
      return hadTrailingNewline && out.length ? `${joined}\n` : joined;
    };
    if (note) {
      if (currentType === 'todo') {
        const loaded = loadTodoRowsFromNote(note);
        todoRows = loaded.rows;
        baseTodoContent = loaded.baseContent;
      } else if (currentType === 'note') {
        noteText = String(note.content || '');
      }
    }
    let pinned = !!note?.pinned;
    let archived = !!note?.archived;
    let reminder = note?.due_date || '';
    let repeat = note?.repeat || 'none';
    let color = note?.color || '';
    let imageUrl = note?.image_url || '';

    const initialMeta = {
      note_type: currentType === 'todo' ? 'checklist' : currentType,
      color: color || null,
      image_url: imageUrl || null,
      pinned,
      archived,
      due_date: reminder || null,
      repeat: repeat || 'none',
    };

    const isMobile = isMobileView;
    let originalCard = null;
    if (note) {
      originalCard = [...body.querySelectorAll('.note-card')]
        .find(card => card.dataset.noteId === String(note.id)) || null;
    }

    const form = document.createElement('div');
    form.className = 'note-form note-form-new';
    form.dataset.noteType = currentType;
    form.innerHTML = `
      <div class="note-form-header">
        <input type="text" class="note-form-title" placeholder="Title" autocomplete="off" />
        <div class="note-form-header-actions">
          <button type="button" class="note-form-remind-btn note-form-head-btn" title="Set reminder" aria-label="Set reminder">
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M18 8A6 6 0 0 0 6 8c0 7-3 9-3 9h18s-3-2-3-9"/><path d="M13.73 21a2 2 0 0 1-3.46 0"/></svg>
          </button>
          <button type="button" class="note-form-head-btn note-form-pin-toggle" title="Pin" aria-label="Pin">
            <svg width="16" height="16" viewBox="0 0 24 28" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="12" y1="17" x2="12" y2="27"/><path d="M5 17h14v-1.76a2 2 0 0 0-1.11-1.79l-1.78-.9A2 2 0 0 1 15 10.76V6h1a2 2 0 0 0 0-4H8a2 2 0 0 0 0 4h1v4.76a2 2 0 0 1-1.11 1.79l-1.78.9A2 2 0 0 0 5 15.24V17z"/></svg>
          </button>
          <button type="button" class="note-form-head-btn note-form-archive-toggle" title="Archive" aria-label="Archive">
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="3" width="20" height="5" rx="1"/><path d="M4 8v11a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8"/><path d="M10 12h4"/></svg>
          </button>
          <button type="button" class="note-form-head-btn note-form-close-mobile" title="Close" aria-label="Close">
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"><line x1="6" y1="6" x2="18" y2="18"/><line x1="18" y1="6" x2="6" y2="18"/></svg>
          </button>
        </div>
      </div>
      <input type="hidden" class="note-form-due" />
      <input type="hidden" class="note-form-repeat" />
      <div class="note-form-reminder-tags"></div>
      <div class="note-form-image-wrap" hidden>
        <img class="note-form-image" alt="" draggable="false" />
        <button type="button" class="note-form-image-rm" title="Remove" aria-label="Remove image"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" aria-hidden="true"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg></button>
      </div>
      <div class="note-form-color-row"></div>
      <div class="note-form-body"></div>
      <div class="note-form-meta">
        <div class="note-form-attach-row">
          <button type="button" class="note-form-attach-btn" data-add="image" title="Add image" aria-label="Add image">
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="8.5" cy="8.5" r="1.5"/><polyline points="21 15 16 10 5 21"/></svg>
          </button>
          <button type="button" class="note-form-attach-btn note-form-color-btn" title="Note color" aria-label="Note color">
            <span class="note-form-color-circle"></span>
          </button>
          <div class="note-form-attachments"></div>
          <input type="file" class="note-attach-input" data-kind="image" accept="image/*" tabindex="-1" />
        </div>
        <div class="note-form-type-seg" role="group" aria-label="Note type">
          <button type="button" class="note-form-type-pill" data-type="note" title="Note" aria-label="Note">
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="4" y1="6" x2="20" y2="6"/><line x1="4" y1="12" x2="20" y2="12"/><line x1="4" y1="18" x2="14" y2="18"/></svg>
            <span class="note-form-type-label">Note</span>
          </button>
          <button type="button" class="note-form-type-pill" data-type="todo" title="Todo" aria-label="Todo">
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><polyline points="8 12 11 15 16 9"/></svg>
            <span class="note-form-type-label">Todo</span>
          </button>
          <button type="button" class="note-form-type-pill" data-type="draw" title="Draw" aria-label="Draw">
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 20h9"/><path d="M16.5 3.5a2.12 2.12 0 0 1 3 3L7 19l-4 1 1-4z"/></svg>
            <span class="note-form-type-label">Draw</span>
          </button>
        </div>
        <div class="note-form-actions-group">
          <span class="note-form-actions-spacer"></span>
          <button type="button" class="note-form-cancel note-form-text-btn">Close</button>
          <button type="button" class="note-form-save note-form-text-btn">Save</button>
        </div>
        <div class="note-form-more-wrap">
          <button type="button" class="note-form-more-btn" title="More" aria-label="More actions">
            <svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><circle cx="12" cy="5" r="1.8"/><circle cx="12" cy="12" r="1.8"/><circle cx="12" cy="19" r="1.8"/></svg>
          </button>
          <div class="note-form-more-menu" hidden>
            <button type="button" class="note-form-more-item note-draw-menu-item" data-draw-tool="text" hidden>
              <span class="note-draw-menu-glyph" style="font-weight:700;font-family:Georgia,serif;width:14px;text-align:center;">T</span>
              <span>Text</span>
            </button>
            <button type="button" class="note-form-more-item note-draw-menu-item" data-draw-tool="line" hidden>
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><line x1="4" y1="20" x2="20" y2="4"/></svg>
              <span>Line</span>
            </button>
            <button type="button" class="note-form-more-item note-draw-menu-item" data-draw-tool="circle" hidden>
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><circle cx="12" cy="12" r="9"/></svg>
              <span>Circle</span>
            </button>
            <button type="button" class="note-form-more-item" data-act="open-window"${note ? '' : ' hidden'}>
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M15 3h6v6"/><path d="M10 14 21 3"/><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/></svg>
              <span>Open full note</span>
            </button>
            <button type="button" class="note-form-more-item" data-act="attach-image">
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="8.5" cy="8.5" r="1.5"/><polyline points="21 15 16 10 5 21"/></svg>
              <span>Add image</span>
            </button>
            <button type="button" class="note-form-more-item" data-act="duplicate">
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/><path d="M12 13v5M9.5 15.5h5"/></svg>
              <span>Make a copy</span>
            </button>
            <button type="button" class="note-form-more-item danger" data-act="delete">
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/></svg>
              <span>Delete</span>
            </button>
          </div>
        </div>
      </div>`;

    const titleEl = form.querySelector('.note-form-title');
    const bodyEl = form.querySelector('.note-form-body');
    const saveBtn = form.querySelector('.note-form-save');
    const cancelBtn = form.querySelector('.note-form-cancel');
    const closeMobileBtn = form.querySelector('.note-form-close-mobile');
    const attachRow = form.querySelector('.note-form-attach-row');
    const attachmentsEl = form.querySelector('.note-form-attachments');
    const imageInput = form.querySelector('.note-attach-input[data-kind="image"]');
    const seg = form.querySelector('.note-form-type-seg');
    const remindBtn = form.querySelector('.note-form-remind-btn');
    const dueInput = form.querySelector('.note-form-due');
    const repeatInput = form.querySelector('.note-form-repeat');
    const pinBtn = form.querySelector('.note-form-pin-toggle');
    const archiveBtn = form.querySelector('.note-form-archive-toggle');
    const moreBtn = form.querySelector('.note-form-more-btn');
    const moreMenu = form.querySelector('.note-form-more-menu');
    titleEl.value = String(note ? (note.title || '') : (initialText || '')).trimStart();
    form.dataset.noteType = currentType;
    if (isReadOnly) {
      titleEl.readOnly = true;
      saveBtn.hidden = true;
    }

    const captureText = () => {
      const ta = bodyEl.querySelector('.note-form-content');
      if (ta) noteText = ta.value;
    };
    const captureTodoRows = () => {
      if (!bodyEl.querySelector('.note-todo-rows')) return;
      todoRows = [...bodyEl.querySelectorAll('.note-todo-row')].map(row => {
        const rawSrc = row.dataset.srcLine;
        const parsedSrc = rawSrc !== undefined && rawSrc !== '' ? Number(rawSrc) : null;
        return {
          id: row.dataset.id || _uid(),
          text: row.querySelector('.note-todo-input')?.value || '',
          done: row.querySelector('.note-todo-check')?.getAttribute('aria-pressed') === 'true',
          indent: Number(row.dataset.indent) || 0,
          srcLine: Number.isInteger(parsedSrc) ? parsedSrc : null,
        };
      });
    };

    const collectSessionDraft = () => {
      if (currentType === 'todo') {
        captureTodoRows();
        return { title: titleEl.value.trim(), content: serializeTodoContent(baseTodoContent, todoRows) };
      }
      if (currentType === 'draw') {
        return { title: titleEl.value.trim(), content: '' };
      }
      captureText();
      return { title: titleEl.value.trim(), content: noteText };
    };

    const initialSessionContent = currentType === 'todo'
      ? serializeTodoContent(baseTodoContent, todoRows)
      : (currentType === 'draw' ? '' : noteText);

    let lastSessionError = null;
    let lastSavedNote = null;
    let conflictBar = null;
    const clearConflictBar = () => {
      conflictBar?.remove();
      conflictBar = null;
    };
    let currentNote = note;
    const applyServerCopy = (serverNote) => {
      if (!serverNote) return;
      currentNote = serverNote;
      titleEl.value = String(serverNote.title || '');
      currentType = typeOf(serverNote.note_type || currentType);
      form.dataset.noteType = currentType;
      if (currentType === 'todo') {
        const loaded = loadTodoRowsFromNote(serverNote);
        todoRows = loaded.rows;
        baseTodoContent = loaded.baseContent;
      } else {
        noteText = String(serverNote.content || '');
        baseTodoContent = '';
      }
      renderBody();
      onNoteReloaded?.(serverNote);
    };
    const applyPendingMeta = async (bodyChanged) => {
      if (!session || !note) return false;
      const desiredType = currentType === 'todo' ? 'checklist' : 'note';
      const metaPatch = {};
      if (desiredType !== initialMeta.note_type) metaPatch.note_type = desiredType;
      if ((color || null) !== initialMeta.color) metaPatch.color = color || null;
      if ((imageUrl || null) !== initialMeta.image_url) metaPatch.image_url = imageUrl || null;
      if (pinned !== initialMeta.pinned) metaPatch.pinned = pinned;
      if ((reminder || null) !== initialMeta.due_date) metaPatch.due_date = reminder || null;
      if (reminder && (repeat || 'none') !== initialMeta.repeat) metaPatch.repeat = repeat || 'none';
      if (archived !== initialMeta.archived) metaPatch.archived = archived;
      if (bodyChanged && imageUrl && !Object.prototype.hasOwnProperty.call(metaPatch, 'image_url')) {
        metaPatch.image_url = imageUrl;
      }
      if (!Object.keys(metaPatch).length) return false;
      if (Object.prototype.hasOwnProperty.call(metaPatch, 'note_type') || Object.prototype.hasOwnProperty.call(metaPatch, 'image_url')) {
        if (session.revision) metaPatch.body_revision = session.revision;
        if (session.base) metaPatch.base_updated_at = session.base;
      }
      const updated = await session.patchMeta(metaPatch);
      if (updated) {
        onNoteSaved?.(updated, true);
        return true;
      }
      return false;
    };
    const showConflictBanner = (conflict) => {
      clearConflictBar();
      const bar = document.createElement('div');
      bar.className = 'note-form-conflict';
      bar.setAttribute('role', 'alert');
      bar.innerHTML = `
        <span>This note changed elsewhere.</span>
        <button type="button" class="note-form-conflict-reload note-form-text-btn">Reload</button>
        <button type="button" class="note-form-conflict-keep note-form-text-btn">Keep mine</button>
      `;
      bar.querySelector('.note-form-conflict-reload').addEventListener('click', async () => {
        clearConflictBar();
        await session?.resolveConflict('reload');
      });
      bar.querySelector('.note-form-conflict-keep').addEventListener('click', async () => {
        clearConflictBar();
        lastSessionError = null;
        await session?.resolveConflict('keep');
        if (!session?.conflict && !lastSessionError) {
          try {
            await applyPendingMeta(true);
          } catch (err) {
            const message = `Could not save note: ${err?.message || err}`;
            if (uiModule?.showError) uiModule.showError(message); else console.error(message);
            return;
          }
          clearDraft({ keepRecovery: true });
          form.remove();
          cleanupForm();
        }
      });
      form.insertBefore(bar, bodyEl);
      conflictBar = bar;
    };

    const sessionNote = note ? { ...note, content: initialSessionContent } : null;
    const session = createSession ? createSession({
      note: sessionNote,
      collect: collectSessionDraft,
      meta: { note_type: currentType === 'todo' ? 'checklist' : currentType },
      readOnly: () => isReadOnly,
      effects: {
        created: (created) => { lastSavedNote = created; onNoteSaved?.(created, false); },
        saved: (savedNote) => { lastSavedNote = savedNote; onNoteSaved?.(savedNote, true); },
        reloaded: (serverNote) => { lastSavedNote = serverNote; applyServerCopy(serverNote); },
        conflict: (c) => { showConflictBanner(c); },
        failed: (err) => { lastSessionError = err; },
        viewOnly: (err) => { lastSessionError = err || new Error('This note is view only'); },
        gone: () => { lastSessionError = new Error('This note was deleted'); },
      },
    }) : null;

    if (session && !isReadOnly) {
      const stored = session.storedDraft();
      const candidate = (stored && !stored.stale && typeof stored.content === 'string')
        ? stored
        : (!note && stored?.recovered?.length ? stored.recovered[stored.recovered.length - 1] : null);
      if (candidate && typeof candidate.content === 'string') {
        if (typeof candidate.title === 'string') titleEl.value = candidate.title;
        if (currentType === 'todo') {
          const loaded = loadTodoRowsFromContent(candidate.content);
          baseTodoContent = loaded.baseContent;
          todoRows = loaded.rows;
        } else if (currentType === 'note') {
          noteText = candidate.content;
        }
        session.restoreDraft();
        session.markDirty();
      } else if (note && stored && (stored.stale || stored.recovered?.length)) {
        // Keep the newer server copy in the editor, and offer the stale/recovered
        // draft to copy from until the user explicitly discards it.
        const staleSource = (stored.stale && typeof stored.content === 'string')
          ? stored
          : stored.recovered[stored.recovered.length - 1];
        const staleText = [staleSource?.title, staleSource?.content].filter(Boolean).join('\n\n')
          || String(staleSource?.content || '');
        if (staleText) {
          const notice = document.createElement('div');
          notice.className = 'note-form-draft-notice';
          notice.setAttribute('role', 'status');
          notice.innerHTML = `
            <span>Unsaved draft from an earlier version is on this device.</span>
            <button type="button" class="note-form-draft-copy note-form-text-btn">Copy draft</button>
            <button type="button" class="note-form-draft-discard note-form-text-btn">Discard</button>
          `;
          notice.querySelector?.('.note-form-draft-copy')?.addEventListener('click', async () => {
            try {
              if (navigator?.clipboard?.writeText) await navigator.clipboard.writeText(staleText);
              uiModule?.showToast?.('Draft copied');
            } catch (_) {
              uiModule?.showError?.('Could not copy draft');
            }
          });
          notice.querySelector?.('.note-form-draft-discard')?.addEventListener('click', () => {
            session.discardDraft({ includeForeign: true });
            notice.remove();
          });
          form.insertBefore(notice, bodyEl);
        }
      }
    }

    const syncToggles = () => {
      remindBtn.classList.toggle('active', !!reminder);
      remindBtn.classList.toggle('has-date', !!reminder);
      pinBtn.classList.toggle('active', pinned);
      archiveBtn.classList.toggle('active', archived);
    };
    dueInput.value = reminder || '';
    repeatInput.value = repeat || 'none';
    const reminderPicker = getReminderPicker?.();
    if (reminderPicker?._wireReminderPicker) {
      reminderPicker._wireReminderPicker(form, {
        onChange: () => {
          reminder = dueInput.value || '';
          repeat = repeatInput.value || 'none';
          syncToggles();
          scheduleDraftSave?.();
        },
      });
    }
    const imageWrap = form.querySelector('.note-form-image-wrap');
    const imageEl = form.querySelector('.note-form-image');
    const renderImagePreview = () => {
      if (!imageWrap || !imageEl) return;
      if (imageUrl) {
        imageEl.src = imageUrl;
        imageWrap.hidden = false;
      } else {
        imageEl.removeAttribute('src');
        imageWrap.hidden = true;
      }
    };
    form.querySelector('.note-form-image-rm')?.addEventListener('click', () => {
      imageUrl = '';
      renderImagePreview();
      scheduleDraftSave?.();
    });
    renderImagePreview();
    const colorRow = form.querySelector('.note-form-color-row');
    const colorBtn = form.querySelector('.note-form-color-btn');
    const colors = getColors?.();
    const renderColors = () => {
      if (!colorRow || !colors?.COLORS) return;
      if (colorBtn) {
        const circle = colorBtn.querySelector('.note-form-color-circle');
        const bg = colors._dotBg(color, color);
        if (circle) circle.style.background = bg || 'transparent';
      }
      colorRow.innerHTML = '';
      const hex = color && !color.startsWith('bg:') ? (colors.COLOR_HEX?.[color] || '') : '';
      const bgUrl = color && color.startsWith('bg:') ? colors._bgImageUrl(color) : '';
      if (bgUrl) {
        form.style.background = '';
        form.style.backgroundImage = `linear-gradient(color-mix(in srgb, var(--panel) 60%, transparent), color-mix(in srgb, var(--panel) 60%, transparent)), url('${bgUrl}')`;
        form.style.backgroundSize = 'cover';
        form.style.backgroundPosition = 'center';
        form.style.borderColor = 'color-mix(in srgb, var(--fg) 25%, var(--border))';
      } else {
        form.style.backgroundImage = '';
        form.style.backgroundSize = '';
        form.style.backgroundPosition = '';
        form.style.background = hex ? `color-mix(in srgb, ${hex} 18%, var(--panel))` : '';
        form.style.borderColor = hex ? `color-mix(in srgb, ${hex} 30%, var(--border))` : '';
      }
      colors.COLORS.forEach(c => {
        const dot = document.createElement('button');
        dot.type = 'button';
        const isCustomActive = c.value === 'custom' && (color || '').startsWith('bg:');
        dot.className = 'note-form-color-dot' + ((c.value === 'custom' ? isCustomActive : color === c.value) ? ' active' : '');
        dot.dataset.color = c.value;
        dot.title = c.name || 'default';
        dot.setAttribute('aria-label', c.name || 'default');
        dot.style.background = colors._dotBg(c.value, color);
        dot.addEventListener('click', async () => {
          if (c.value === 'custom') {
            try {
              const url = await colors._pickCustomBgImage?.();
              if (!url) return;
              let bgPath = url;
              try { const u = new URL(url, window.location.origin); if (u.origin === window.location.origin) bgPath = u.pathname + u.search; } catch (_) {}
              color = `bg:${bgPath}`;
              renderColors();
              colorRow.classList.remove('open');
            } catch (_) {}
            return;
          }
          color = c.value;
          renderColors();
          colorRow.classList.remove('open');
        });
        colorRow.appendChild(dot);
      });
    };
    colorBtn?.addEventListener('click', (e) => {
      e.preventDefault();
      e.stopPropagation();
      colorRow.classList.toggle('open');
    });
    renderColors();
    syncToggles();
    pinBtn.addEventListener('click', () => { pinned = !pinned; syncToggles(); });
    archiveBtn.addEventListener('click', () => {
      if (note) {
        const id = note.id;
        clearDraft();
        form.remove();
        cleanupForm();
        archiveNote?.(id);
        return;
      }
      archived = true;
      syncToggles();
      save();
    });
    moreBtn.addEventListener('click', (e) => {
      e.preventDefault();
      e.stopPropagation();
      moreMenu.hidden = !moreMenu.hidden;
    });
    moreMenu.querySelectorAll('[data-draw-tool]').forEach(item => {
      item.addEventListener('click', () => {
        moreMenu.hidden = true;
        const tool = item.dataset.drawTool;
        const btn = { text: '.note-form-draw-text', line: '.note-form-draw-line', circle: '.note-form-draw-circle' }[tool];
        bodyEl.querySelector(btn)?.click();
      });
    });
    moreMenu.querySelector('[data-act="open-window"]')?.addEventListener('click', () => {
      moreMenu.hidden = true;
      if (!note) return;
      closeForm();
      openFullNote?.(note.id);
    });
    moreMenu.querySelector('[data-act="attach-image"]').addEventListener('click', () => {
      moreMenu.hidden = true;
      imageInput.click();
    });
    moreMenu.querySelector('[data-act="duplicate"]').addEventListener('click', () => {
      moreMenu.hidden = true;
      if (!note) { uiModule?.showToast?.('Save the note first to copy it'); return; }
      duplicateNote?.(note.id);
    });
    moreMenu.querySelector('[data-act="delete"]').addEventListener('click', () => {
      moreMenu.hidden = true;
      clearDraft();
      if (!note) { closeForm(); return; }
      deleteNote?.(note.id);
      form.remove();
      cleanupForm();
    });
    const closeMoreMenu = (e) => {
      if (!moreMenu.hidden && !moreMenu.contains(e.target)) moreMenu.hidden = true;
    };
    document.addEventListener('click', closeMoreMenu);
    form.addEventListener('focusin', (e) => {
      if (!moreMenu.hidden && !moreMenu.contains(e.target) && e.target !== moreBtn && !moreBtn.contains(e.target)) moreMenu.hidden = true;
    });
    form.addEventListener('input', () => { if (!moreMenu.hidden) moreMenu.hidden = true; });

    let draftTimer = null;
    const writeDraftNow = () => {
      clearTimeout(draftTimer);
      draftTimer = null;
      if (isReadOnly) return;
      if (session) {
        session.flushBackup();
        if (!note && session.dirty) {
          try {
            const d = collectSessionDraft();
            if (d.title || d.content) {
              localStorage.setItem('odysseus-note-draft-__new__', JSON.stringify({ _ts: Date.now(), title: d.title, content: d.content }));
            }
          } catch (_) {}
        }
      }
    };
    const scheduleDraftSave = () => {
      if (isReadOnly) return;
      if (session) {
        session.markDirty();
      }
    };
    const clearNewNoteDrafts = () => {
      try {
        localStorage.removeItem('odysseus-note-draft-__new__');
        localStorage.removeItem('odysseus-note-recovery-__new__');
        if (typeof localStorage.length === 'number' && typeof localStorage.key === 'function') {
          const toRemove = [];
          for (let i = 0; i < localStorage.length; i++) {
            const k = localStorage.key(i);
            if (k && k.startsWith('odysseus-note-draft-__new__')) toRemove.push(k);
          }
          for (const k of toRemove) localStorage.removeItem(k);
        }
      } catch (_) {}
    };
    const clearDraft = ({ keepRecovery = false } = {}) => {
      clearTimeout(draftTimer);
      draftTimer = null;
      if (!note) {
        if (session) session.discardDraft({ includeForeign: true });
        clearNewNoteDrafts();
        return;
      }
      if (!keepRecovery && session) {
        session.discardDraft();
      }
    };

    const insertMarkdown = (markdown) => {
      if (currentType === 'todo') {
        captureTodoRows();
        todoRows.push({ id: _uid(), text: markdown, done: false });
        renderBody();
        return;
      }
      const ta = bodyEl.querySelector('.note-form-content');
      if (!ta) return;
      const prefix = ta.value && !ta.value.endsWith('\n') ? '\n' : '';
      ta.value = `${ta.value}${prefix}${markdown}`;
      noteText = ta.value;
      ta.focus();
      ta.setSelectionRange(ta.value.length, ta.value.length);
    };
    const appendAttachmentPreview = (name, url, isImage) => {
      if (!attachmentsEl) return;
      const chip = document.createElement('span');
      chip.className = 'note-form-attachment-chip';
      if (isImage) {
        const img = document.createElement('img');
        img.src = url; img.alt = name; chip.appendChild(img);
      }
      const label = document.createElement('span');
      label.className = 'note-form-attachment-name'; label.textContent = name;
      chip.appendChild(label); attachmentsEl.appendChild(chip);
    };
    const renderTodoRows = () => {
      const wrap = document.createElement('div');
      wrap.className = 'note-todo-rows';
      if (!todoRows.length) todoRows = [{ id: _uid(), text: '', done: false }];
      todoRows.forEach((item, index) => {
        const row = document.createElement('div');
        row.className = 'note-todo-row';
        row.dataset.id = item.id;
        row.dataset.indent = String(Number(item.indent) || 0);
        row.dataset.srcLine = Number.isInteger(item.srcLine) ? String(item.srcLine) : '';
        if (Number(item.indent) > 0 && row.style) row.style.marginLeft = `${Number(item.indent) * 16}px`;
        row.innerHTML = `
          <button type="button" class="note-todo-check" aria-pressed="${item.done ? 'true' : 'false'}" aria-label="Mark done">
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><polyline points="8 12 11 15 16 9"/></svg>
          </button>
          <input type="text" class="note-todo-input" placeholder="Add a to-do..." autocomplete="off" />
          <button type="button" class="note-todo-remove" title="Remove item" aria-label="Remove item"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" aria-hidden="true"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg></button>`;
        row.querySelector('.note-todo-input').value = item.text;
        row.querySelector('.note-todo-check').addEventListener('click', (e) => {
          e.preventDefault();
          item.done = !item.done;
          row.querySelector('.note-todo-check').setAttribute('aria-pressed', String(item.done));
          row.classList.toggle('done', item.done);
          scheduleDraftSave();
        });
        row.querySelector('.note-todo-input').addEventListener('keydown', (e) => {
          if (e.key === 'Enter') {
            e.preventDefault();
            captureTodoRows();
            todoRows.splice(index + 1, 0, { id: _uid(), text: '', done: false, indent: Number(item.indent) || 0 });
            renderBody();
            scheduleDraftSave();
            const inputs = bodyEl.querySelectorAll('.note-todo-input');
            inputs[Math.min(index + 1, inputs.length - 1)]?.focus();
          }
        });
        row.querySelector('.note-todo-remove').addEventListener('click', () => {
          captureTodoRows();
          todoRows.splice(index, 1);
          renderBody();
          scheduleDraftSave();
        });
        row.classList.toggle('done', item.done);
        wrap.appendChild(row);
      });
      const add = document.createElement('button');
      add.type = 'button';
      add.className = 'note-todo-add';
      add.textContent = '+ Add item';
      add.addEventListener('click', () => {
        captureTodoRows();
        todoRows.push({ id: _uid(), text: '', done: false, indent: 0 });
        renderBody();
        scheduleDraftSave();
        bodyEl.querySelectorAll('.note-todo-input')[todoRows.length - 1]?.focus();
      });
      wrap.appendChild(add);
      bodyEl.replaceChildren(wrap);
    };
    const renderBody = () => {
      if (attachRow) attachRow.hidden = currentType === 'draw';
      moreMenu?.querySelectorAll('[data-draw-tool]').forEach(item => { item.hidden = currentType !== 'draw'; });
      if (currentType === 'draw') {
        const drawing = getDrawing?.();
        if (!drawing) {
          bodyEl.innerHTML = '<div class="note-form-content-reader">Drawing is unavailable.</div>';
          return;
        }
        bodyEl.innerHTML = drawing._buildDrawHtml();
        if (isMobile) {
          const canvas = bodyEl.querySelector('.note-form-canvas');
          if (canvas) {
            const availW = Math.max(200, window.innerWidth - 28);
            const availH = Math.max(220, (window.visualViewport?.height || window.innerHeight) - 210);
            canvas.width = 600;
            canvas.height = Math.max(320, Math.round(600 * availH / availW));
          }
        }
        drawing._wireCanvas(bodyEl, note?.image_url || null);
        return;
      }
      if (currentType === 'todo') {
        renderTodoRows();
        return;
      }
      const ta = document.createElement('textarea');
      ta.className = 'note-form-content';
      ta.rows = 4;
      ta.placeholder = 'Take a note...';
      ta.value = noteText;
      ta.addEventListener('input', () => { noteText = ta.value; });
      bodyEl.replaceChildren(ta);
    };
    const setType = (type) => {
      const next = typeOf(type);
      if (next === currentType) return;
      if (currentType === 'todo') {
        captureTodoRows();
        noteText = serializeTodoContent(baseTodoContent, todoRows);
      } else captureText();
      if (next === 'todo') {
        const loaded = loadTodoRowsFromContent(noteText);
        baseTodoContent = loaded.baseContent;
        todoRows = loaded.rows.length ? loaded.rows : [{ id: _uid(), text: '', done: false, indent: 0, srcLine: null }];
      } else if (next === 'note' && currentType === 'todo') {
        baseTodoContent = '';
      }
      currentType = next;
      form.dataset.noteType = currentType;
      seg.classList.toggle('is-todo', currentType === 'todo');
      seg.classList.toggle('is-draw', currentType === 'draw');
      seg.querySelectorAll('.note-form-type-pill').forEach(btn => {
        const on = btn.dataset.type === currentType;
        btn.classList.toggle('active', on);
        btn.setAttribute('aria-pressed', on ? 'true' : 'false');
      });
      renderBody();
      scheduleDraftSave?.();
      if (currentType !== 'draw') (bodyEl.querySelector('.note-form-content') || bodyEl.querySelector('.note-todo-input'))?.focus();
    };
    seg.classList.toggle('is-todo', currentType === 'todo');
    seg.classList.toggle('is-draw', currentType === 'draw');
    seg.querySelectorAll('.note-form-type-pill').forEach(btn => {
      const on = btn.dataset.type === currentType;
      btn.classList.toggle('active', on);
      btn.setAttribute('aria-pressed', on ? 'true' : 'false');
      btn.addEventListener('click', (e) => { e.stopPropagation(); setType(btn.dataset.type); });
    });
    renderBody();

    const wireAttach = () => {
      attachRow.querySelector('[data-add="image"]').addEventListener('click', () => imageInput.click());
      imageInput.addEventListener('change', async () => {
        const file = imageInput.files?.[0]; imageInput.value = ''; if (!file) return;
        try {
          if (!uploadFile) throw new Error('Upload unavailable');
          const uploaded = await uploadFile(file);
          const alt = String(file.name || 'image').replace(/[\[\]]/g, '');
          imageUrl = uploaded.url;
          renderImagePreview();
          scheduleDraftSave?.();
        } catch (_) { uiModule?.showError?.('Image upload failed'); }
      });
    };
    wireAttach();
    form.addEventListener('input', scheduleDraftSave);
    form.addEventListener('change', scheduleDraftSave);
    window.addEventListener('pagehide', writeDraftNow);

    const visualViewport = window.visualViewport;
    const syncViewport = () => {
      if (!isMobile || !visualViewport) return;
      form.style.setProperty('--note-vv-h', `${visualViewport.height}px`);
      form.style.setProperty('--note-vv-top', `${visualViewport.offsetTop || 0}px`);
    };
    if (isMobile) {
      syncViewport();
      visualViewport?.addEventListener('resize', syncViewport);
      visualViewport?.addEventListener('scroll', syncViewport);
    }
    let formResizeObserver = null;
    const cleanupForm = () => {
      clearTimeout(draftTimer);
      window.removeEventListener('pagehide', writeDraftNow);
      visualViewport?.removeEventListener('resize', syncViewport);
      visualViewport?.removeEventListener('scroll', syncViewport);
      formResizeObserver?.disconnect();
      formResizeObserver = null;
      document.removeEventListener('click', closeMoreMenu);
      document.body.classList.remove('notes-note-editing');
    };
    const closeForm = () => {
      if (currentType !== 'draw') writeDraftNow();
      if (originalCard && form.isConnected && !originalCard.isConnected) form.replaceWith(originalCard);
      else form.remove();
      cleanupForm();
    };
    cancelBtn.addEventListener('click', closeForm);
    closeMobileBtn.addEventListener('click', closeForm);
    form.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') {
        if (moreMenu && !moreMenu.hidden) { moreMenu.hidden = true; e.preventDefault(); return; }
        e.preventDefault(); closeForm();
      }
      else if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); save(); }
    });
    titleEl.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { e.preventDefault(); (bodyEl.querySelector('.note-form-content') || bodyEl.querySelector('.note-todo-input') || bodyEl.querySelector('.note-form-canvas'))?.focus(); }
    });

    let saving = false;
    async function save() {
      if (saving || isReadOnly) return;
      captureText();
      if (currentType === 'todo') captureTodoRows();
      const title = titleEl.value.trim();
      if (!note && currentType === 'note' && !title && !noteText.trim()) { closeForm(); return; }
      if (!note && currentType === 'todo' && !title && !todoRows.some(r => r.text.trim())) { closeForm(); return; }
      saving = true;
      saveBtn.disabled = true;
      cancelBtn.disabled = true;
      saveBtn.textContent = 'Saving…';
      try {
        if (currentType === 'draw') {
          if (!createNote) throw new Error('Notes are unavailable');
          const drawing = getDrawing?.();
          const upload = await drawing?._uploadCanvasAsPng(bodyEl.querySelector('.note-form-canvas'));
          if (!upload?.url) throw new Error('Failed to save drawing');
          const existingContent = currentNote ? String(currentNote.content || '') : '';
          const payload = { title, note_type: 'draw', content: existingContent, image_url: upload.url };
          if (upload.galleryId) payload.gallery_id = upload.galleryId;
          payload.color = color || null;
          if (pinned) payload.pinned = true;
          if (reminder) payload.due_date = reminder;
          if (reminder && repeat && repeat !== 'none') payload.repeat = repeat;
          if (archived) payload.archived = true;
          if (note) {
            payload.id = note.id;
            payload.body_revision = session?.revision || note.body_revision;
            payload.base_updated_at = session?.base || note.updated_at;
          }
          await createNote(payload);
          clearDraft();
          form.remove();
          cleanupForm();
          return;
        }

        if (session) {
          lastSessionError = null;
          lastSavedNote = null;
          const desiredType = currentType === 'todo' ? 'checklist' : 'note';
          const metaPatch = {};
          if (!note) {
            metaPatch.note_type = desiredType;
            metaPatch.color = color || null;
            if (imageUrl) metaPatch.image_url = imageUrl;
            if (pinned) metaPatch.pinned = true;
            if (reminder) metaPatch.due_date = reminder;
            if (reminder && repeat && repeat !== 'none') metaPatch.repeat = repeat;
            await session.patchMeta(metaPatch);
            session.markDirty();
            await session.flush();
            if (lastSessionError) throw lastSessionError;
            if (archived && session.id) {
              try {
                const archivedNote = await session.patchMeta({ archived: true });
                if (archivedNote) onNoteSaved?.(archivedNote, true);
              } catch (_) {}
            }
            clearDraft();
            form.remove();
            cleanupForm();
            return;
          }

          const draftNow = collectSessionDraft();
          const bodyChanged = draftNow.title !== session.saved.title || draftNow.content !== session.saved.content;
          if (bodyChanged) {
            session.markDirty();
            await session.flush();
            if (session.conflict) {
              saving = false; saveBtn.disabled = false; cancelBtn.disabled = false; saveBtn.textContent = 'Save';
              return;
            }
            if (lastSessionError) throw lastSessionError;
          }

          let rendered = Boolean(lastSavedNote);
          if (await applyPendingMeta(bodyChanged)) rendered = true;

          clearDraft({ keepRecovery: true });
          if (!rendered) {
            if (onNoteSaved) {
              form.remove();
              onNoteSaved(currentNote, true);
            } else if (originalCard && form.isConnected && !originalCard.isConnected) {
              form.replaceWith(originalCard);
            } else {
              form.remove();
            }
          } else {
            form.remove();
          }
          cleanupForm();
          return;
        }

        if (!createNote) throw new Error('Notes are unavailable');
        let payload;
        if (currentType === 'todo') {
          const items = todoRows.map(r => ({ id: r.id || _uid(), text: String(r.text || '').trim(), done: !!r.done, indent: Number(r.indent) || 0 })).filter(r => r.text);
          payload = { title, note_type: 'checklist', content: '', items };
        } else {
          payload = { title, note_type: 'note', content: noteText };
        }
        payload.color = color || null;
        if (imageUrl) payload.image_url = imageUrl;
        if (pinned) payload.pinned = true;
        if (reminder) payload.due_date = reminder;
        if (reminder && repeat && repeat !== 'none') payload.repeat = repeat;
        if (archived) payload.archived = true;
        if (note) { payload.id = note.id; payload.body_revision = note.body_revision; }
        await createNote(payload);
        clearDraft();
        form.remove();
        cleanupForm();
      } catch (err) {
        saving = false; saveBtn.disabled = false; cancelBtn.disabled = false; saveBtn.textContent = 'Save';
        const message = `Could not save note: ${err?.message || err}`;
        if (uiModule?.showError) uiModule.showError(message); else console.error(message);
      }
    }
    saveBtn.addEventListener('click', save);

    if (isMobile) {
      document.body.classList.add('notes-note-editing');
      document.body.appendChild(form);
    } else if (originalCard) {
      originalCard.replaceWith(form);
    } else {
      body.prepend(form);
    }
    if (!isMobile) {
      const pane = form.closest('.notes-pane');
      const syncGridSpan = () => {
        if (!pane?.classList.contains('notes-view-grid')) {
          form.style.gridRowEnd = '';
          return;
        }
        const rows = Math.max(76, Math.ceil((form.scrollHeight + 8) / 4));
        form.style.gridRowEnd = `span ${rows}`;
      };
      syncGridSpan();
      requestAnimationFrame(syncGridSpan);
      if ('ResizeObserver' in window) {
        formResizeObserver = new ResizeObserver(syncGridSpan);
        formResizeObserver.observe(form);
      }
    }
    const focusEditor = () => {
      if (initialText && !note) {
        titleEl.focus();
        try { titleEl.setSelectionRange(titleEl.value.length, titleEl.value.length); } catch (_) {}
        return;
      }
      const target = bodyEl.querySelector('.note-form-content')
        || bodyEl.querySelector('.note-todo-input')
        || bodyEl.querySelector('.note-form-canvas')
        || titleEl;
      try { target?.focus({ preventScroll: true }); } catch (_) { target?.focus(); }
    };
    if (isMobile) {
      focusEditor();
      requestAnimationFrame(() => {
        const active = document.activeElement;
        if (active !== bodyEl.querySelector('.note-form-content') && active !== bodyEl.querySelector('.note-todo-input')) focusEditor();
      });
    } else requestAnimationFrame(focusEditor);
    return form;
  }

  function _renderQuickAdd(body) {
    const wrap = document.createElement('div');
    wrap.className = 'notes-quick-add';
    wrap.innerHTML = `
    <input type="text" class="notes-quick-input" placeholder="Add a note…" />
    <button class="notes-quick-icon" data-action="photo" title="Attach photo">
      <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="8.5" cy="8.5" r="1.5"/><polyline points="21 15 16 10 5 21"/></svg>
    </button>
  `;
    body.appendChild(wrap);

    const input = wrap.querySelector('.notes-quick-input');
    const expand = () => { const text = input.value; input.value = ''; _openInlineForm('note', text); };
    input.addEventListener('click', expand);
    input.addEventListener('input', expand);
    wrap.querySelector('[data-action="photo"]').addEventListener('click', (e) => {
      e.stopPropagation();
      const form = _openInlineForm('note');
      form?.querySelector('.note-attach-input[data-kind="image"]')?.click();
    });
  }

  function newNote() {
    const mobile = document.body.classList.contains('notes-mobile-mode')
      || ('ontouchstart' in window && window.innerWidth <= 768);
    if (mobile) {
      _openInlineForm('note');
      if (!state.open) openPanel();
      return;
    }
    const openForm = () => requestAnimationFrame(() => _openInlineForm('note'));
    if (state.open) {
      openForm();
      return;
    }
    openPanel();
    let tries = 0;
    const waitForPanel = () => {
      if (state.open && !state.loading && document.querySelector('#notes-pane .notes-pane-body')) {
        openForm();
        return;
      }
      if (++tries < 100) setTimeout(waitForPanel, 50);
    };
    setTimeout(waitForPanel, 0);
  }

  return { _renderQuickAdd, _openInlineForm, newNote };
}
