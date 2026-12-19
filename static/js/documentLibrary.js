// static/js/documentLibrary.js
/**
 * Document Library: modal with Chats / Documents / Research / Archive tabs.
 * Stable public entry point and modal/tab integration coordinator.
 */

import uiModule from './ui.js?v=20260916largetoolscroll1';
import sessionModule from './sessions.js';
import markdownModule from './markdown.js';
import { makeWindowDraggable } from './windowDrag.js';
import { langIcon } from './langIcons.js?v=20260831richtexttools91';
import {
  enhanceLibrarySortSelect,
  closeLibrarySortMenus,
} from './document/ui/library/sortPicker.js';
import { createTabCascadeTracker } from './document/ui/library/cardMenus.js';
import { createDocumentActions } from './document/ui/library/documentActions.js';
import { createDocumentsView } from './document/ui/library/documentsView.js';
import { copyChatById, createChatsView } from './document/ui/library/chatsView.js';
import { createResearchView } from './document/ui/library/researchView.js';
import { createArchiveView } from './document/ui/library/archiveView.js';

// ── Injected references from documentModule ──
let API_BASE = '';
let _esc;          // HTML-escape function
let _getDocs;      // () => Map of open docs
let _isOpenFn;     // () => boolean: is doc panel open
let _createDocument;
let _newDocument;
let _loadDocument;
let _prepareDocumentOpen;
let _switchToDoc;
let _openPanel;
let _addDocToTabs;
let _syncDocIndicator;

export function initLibrary(config) {
  API_BASE = config.apiBase;
  _esc = config.esc;
  _getDocs = config.getDocs;
  _isOpenFn = config.isOpen;
  _createDocument = config.createDocument;
  _newDocument = config.newDocument;
  _loadDocument = config.loadDocument;
  _prepareDocumentOpen = config.prepareDocumentOpen;
  _switchToDoc = config.switchToDoc;
  _openPanel = config.openPanel;
  _addDocToTabs = config.addDocToTabs;
  _syncDocIndicator = config.syncDocIndicator;
}

// ── Modal lifecycle state ──
let _libraryOpen = false;
let _libraryEscHandler = null;
let _libScrollBound = false;
let _activeDocumentsView = null;

// Track which tabs have already played their domino-in cascade so we only
// animate the *first* time content loads per page session; tab swaps and
// re-renders after that are instant.
const _maybeCascadeGrid = createTabCascadeTracker();

// Infinite scroll for the library (mobile + desktop), covering EVERY tab:
// Documents, Chats, Research, Archive all render a `.doclib-inline-load-more`
// button (regenerated fresh each render).
if (!_libScrollBound) {
  _libScrollBound = true;
  let _tick = false;
  const _maybeAutoLoad = () => {
    _tick = false;
    if (!_libraryOpen) return;
    for (const btn of document.querySelectorAll('.doclib-inline-load-more')) {
      if (btn.dataset.autoLoaded) continue;
      if (!btn.offsetParent) continue;
      if (btn.getBoundingClientRect().top > window.innerHeight + 600) continue;
      btn.dataset.autoLoaded = '1';
      btn.click();
      break;
    }
  };
  document.addEventListener('scroll', () => {
    if (_tick) return;
    _tick = true;
    requestAnimationFrame(_maybeAutoLoad);
  }, true);
}

const _TAB_HEADERS = {
  chats: {
    label: 'Chats',
    svg: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>',
  },
  documents: {
    label: 'Documents',
    svg: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="8" y1="13" x2="16" y2="13"/><line x1="8" y1="17" x2="13" y2="17"/></svg>',
  },
  research: {
    label: 'Research',
    svg: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="8"/><path d="M21 21l-4.35-4.35"/><line x1="11" y1="8" x2="11" y2="14"/><line x1="8" y1="11" x2="14" y2="11"/></svg>',
  },
  archive: {
    label: 'Archive',
    svg: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="21 8 21 21 3 21 3 8"/><rect x="1" y="3" width="22" height="5"/><line x1="10" y1="12" x2="14" y2="12"/></svg>',
  },
};

function _buildLibraryModalHtml() {
  return `
      <div class="modal-content doclib-modal-content" style="width:min(640px, 92vw);background:var(--bg);">
        <div class="modal-header">
          <h4 id="doclib-header-title"><span id="doclib-header-icon" style="vertical-align:-2px;margin-right:4px;display:inline-flex;"></span><span id="doclib-header-text">Library</span></h4>
          <button class="close-btn" id="doclib-close">\u2716</button>
        </div>
        <div class="lib-tabs" id="doclib-lib-tabs" style="padding:0 10px;">
          <button class="lib-tab" data-doclib-tab="chats"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-1px;margin-right:3px;"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>Chats</button>
          <button class="lib-tab active" data-doclib-tab="documents"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-1px;margin-right:3px;"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="8" y1="13" x2="16" y2="13"/><line x1="8" y1="17" x2="13" y2="17"/></svg>Documents</button>
          <button class="lib-tab" data-doclib-tab="research"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="vertical-align:-1px;margin-right:3px;"><circle cx="11" cy="11" r="8"/><path d="M21 21l-4.35-4.35"/><line x1="11" y1="8" x2="11" y2="14"/><line x1="8" y1="11" x2="14" y2="11"/></svg>Research</button>
          <button class="lib-tab" data-doclib-tab="archive"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-1px;margin-right:3px;"><polyline points="21 8 21 21 3 21 3 8"/><rect x="1" y="3" width="22" height="5"/><line x1="10" y1="12" x2="14" y2="12"/></svg>Archive</button>
        </div>
        <div class="modal-body" style="display:flex;flex-direction:column;gap:10px;overflow:hidden;">
          <div id="doclib-panel-chats" data-doclib-panel="chats" class="admin-card" style="display:none;flex:1;flex-direction:column;overflow:hidden;">
            <div style="display:flex;align-items:baseline;gap:8px;margin-bottom:2px;">
              <h2 style="margin:0;padding:0;line-height:1;"><svg class="doclib-section-title-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>Chats <span id="doclib-chats-stats" class="memory-count" style="font-size:0.6em;opacity:0.6;font-weight:normal"></span></h2>
            </div>
            <p class="memory-desc doclib-desc">All active chat sessions. Click to open.</p>
            <div class="memory-toolbar">
              <div class="memory-category-filters">
                <select class="memory-sort-select" id="doclib-chats-sort">
                  <option value="recent">Recent</option>
                  <option value="oldest">Oldest</option>
                  <option value="most-messages">Most messages</option>
                  <option value="alpha">A\u2013Z</option>
                </select>
                <button class="memory-toolbar-btn" id="doclib-chats-tidy-btn" title="AI tidy: delete junk sessions and organize into folders"><svg width="11" height="11" viewBox="0 0 24 24" fill="currentColor" style="vertical-align:-1px;margin-right:2px;color:var(--accent, var(--red));"><path d="M12 0L14.59 8.41L23 12L14.59 15.59L12 24L9.41 15.59L1 12L9.41 8.41Z"/></svg> Tidy</button>
                <button class="memory-toolbar-btn" id="doclib-chats-select-btn">Select</button>
              </div>
              <input type="text" id="doclib-chats-search" placeholder="Search chats\u2026" class="memory-search-input" />
              <div id="doclib-chats-chips" class="doclib-lang-chips"></div>
            </div>
            <div id="doclib-chats-bulk" class="memory-bulk-bar hidden" style="margin-bottom:5px;">
              <label class="memory-bulk-check-all" style="position:relative;top:0px;left:-1px;"><input type="checkbox" id="doclib-chats-select-all" style="position:relative;top:0px;"> All</label>
              <span id="doclib-chats-selected-count">0 Selected</span>
              <button class="memory-toolbar-btn" id="doclib-chats-bulk-archive" style="position:relative;top:-3px;left:2px;"><svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-1px;margin-right:3px;"><polyline points="21 8 21 21 3 21 3 8"/><rect x="1" y="3" width="22" height="5"/><line x1="10" y1="12" x2="14" y2="12"/></svg>Archive</button>
              <button class="memory-toolbar-btn danger" id="doclib-chats-bulk-delete" style="position:relative;left:2px;"><svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-1px;margin-right:3px;"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6"/><path d="M14 11v6"/></svg>Delete</button>
              <button class="memory-toolbar-btn" id="doclib-chats-bulk-cancel" title="Cancel (Esc)" style="margin-left:4px;padding:3px 6px;position:relative;left:2px;"><svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg></button>
            </div>
            <div id="doclib-chats-grid" class="doclib-grid"></div>
          </div>
          <div id="doclib-panel-archive" data-doclib-panel="archive" class="admin-card" style="display:none;flex:1;flex-direction:column;overflow:hidden;">
            <div style="display:flex;align-items:baseline;gap:8px;margin-bottom:2px;">
              <h2 style="margin:0;padding:0;line-height:1;position:relative;top:2px;"><svg class="doclib-section-title-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="21 8 21 21 3 21 3 8"/><rect x="1" y="3" width="22" height="5"/><line x1="10" y1="12" x2="14" y2="12"/></svg>Archive <span id="doclib-arc-stats" class="memory-count" style="font-size:0.6em;opacity:0.6;font-weight:normal"></span></h2>
            </div>
            <p class="memory-desc doclib-desc" style="position:relative;top:0.5px;">Archived sessions. Restore to make active again.</p>
            <div class="memory-toolbar">
              <div class="memory-category-filters">
                <select class="memory-sort-select" id="doclib-arc-sort">
                  <option value="recent">Recent</option>
                  <option value="oldest">Oldest</option>
                  <option value="most-messages">Most messages</option>
                  <option value="alpha">A\u2013Z</option>
                </select>
                <button class="memory-toolbar-btn" id="doclib-arc-select-btn">Select</button>
              </div>
              <input type="text" id="doclib-arc-search" placeholder="Search archive\u2026" class="memory-search-input" />
              <div id="doclib-arc-chips" class="doclib-lang-chips"></div>
            </div>
            <div id="doclib-arc-bulk" class="memory-bulk-bar hidden" style="margin-bottom:5px;">
              <label class="memory-bulk-check-all" style="position:relative;top:0px;left:1px;"><input type="checkbox" id="doclib-arc-select-all"> All</label>
              <span id="doclib-arc-selected-count">0 Selected</span>
              <button class="memory-toolbar-btn" id="doclib-arc-bulk-restore" style="position:relative;top:-3px;"><svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-1px;margin-right:3px;"><polyline points="1 4 1 10 7 10"/><path d="M3.51 15a9 9 0 1 0 2.13-9.36L1 10"/></svg>Restore</button>
              <button class="memory-toolbar-btn danger" id="doclib-arc-bulk-delete"><svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-1px;margin-right:3px;"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6"/><path d="M14 11v6"/></svg>Delete</button>
              <button class="memory-toolbar-btn" id="doclib-arc-bulk-cancel" title="Cancel (Esc)" style="margin-left:4px;padding:3px 6px;"><svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg></button>
            </div>
            <div id="doclib-arc-grid" class="doclib-grid"></div>
          </div>
          <div id="doclib-panel-research" data-doclib-panel="research" class="admin-card" style="display:none;flex:1;flex-direction:column;overflow:hidden;">
            <div style="display:flex;align-items:baseline;gap:8px;margin-bottom:2px;margin-top:10px;">
              <h2 style="margin:0;padding:0;line-height:1;"><svg class="doclib-section-title-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><circle cx="11" cy="11" r="8"/><path d="M21 21l-4.35-4.35"/><line x1="11" y1="8" x2="11" y2="14"/><line x1="8" y1="11" x2="14" y2="11"/></svg>Research <span id="doclib-research-stats" class="memory-count" style="font-size:0.6em;opacity:0.6;font-weight:normal"></span></h2>
            </div>
            <p class="memory-desc doclib-desc" style="position:relative;top:-1px;">Completed deep research reports. Click to view.</p>
            <div class="memory-toolbar">
              <div class="memory-category-filters">
                <select class="memory-sort-select" id="doclib-research-sort">
                  <option value="recent">Recent</option>
                  <option value="oldest">Oldest</option>
                  <option value="most-sources">Most sources</option>
                  <option value="alpha">A\u2013Z</option>
                </select>
                <button class="memory-toolbar-btn" id="doclib-research-tidy-btn" title="Tidy: delete research with no sources or empty reports">Tidy</button>
                <button class="memory-toolbar-btn" id="doclib-research-select-btn">Select</button>
              </div>
              <input type="text" id="doclib-research-search" placeholder="Search research\u2026" class="memory-search-input" />
            </div>
            <div id="doclib-research-bulk" class="memory-bulk-bar hidden" style="margin-bottom:5px;">
              <label class="memory-bulk-check-all" style="position:relative;top:0px;left:1px;"><input type="checkbox" id="doclib-research-select-all"> All</label>
              <span id="doclib-research-selected-count">0 Selected</span>
              <button class="memory-toolbar-btn" id="doclib-research-bulk-archive" style="position:relative;top:-2px;"><svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-1px;margin-right:3px;"><polyline points="21 8 21 21 3 21 3 8"/><rect x="1" y="3" width="22" height="5"/><line x1="10" y1="12" x2="14" y2="12"/></svg>Archive</button>
              <button class="memory-toolbar-btn danger" id="doclib-research-bulk-delete" style="position:relative;top:-2px;"><svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-1px;margin-right:3px;"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6"/><path d="M14 11v6"/></svg>Delete</button>
              <button class="memory-toolbar-btn" id="doclib-research-bulk-cancel" title="Cancel (Esc)" style="margin-left:4px;padding:3px 6px;position:relative;top:-2px;"><svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg></button>
            </div>
            <div id="doclib-research-grid" class="doclib-grid"></div>
          </div>
          <div data-doclib-panel="documents" class="admin-card" style="flex:1;display:flex;flex-direction:column;overflow:hidden;">
            <div style="display:flex;align-items:baseline;gap:8px;margin-bottom:2px;">
              <h2 style="margin:0;padding:0;line-height:1;"><svg class="doclib-section-title-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="8" y1="13" x2="16" y2="13"/><line x1="8" y1="17" x2="13" y2="17"/></svg>Documents <span id="doclib-stats" class="memory-count" style="font-size:0.6em;opacity:0.6;font-weight:normal"></span></h2>
              <button class="memory-toolbar-btn" id="doclib-import-file-btn" title="Import files from disk" style="margin-left:auto;"><svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="var(--accent, var(--red))" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-1px;margin-right:2px;"><polyline points="7 10 12 5 17 10"/><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="21" x2="19" y2="21"/></svg> Import</button>
              <button class="memory-toolbar-btn" id="doclib-create-btn" title="Create new blank document"><svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="var(--accent, var(--red))" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-1px;margin-right:3px;"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="16" y1="13" x2="8" y2="13"/><line x1="16" y1="17" x2="8" y2="17"/><polyline points="10 9 9 9 8 9"/></svg> Create</button>
            </div>
            <p class="memory-desc doclib-desc">Open documents in a session, clone to a new or import new files.</p>
            <div class="memory-toolbar">
              <div class="memory-category-filters">
                <select class="memory-sort-select" id="doclib-sort">
                  <option value="recent">Recent</option>
                  <option value="oldest">Oldest</option>
                  <option value="edits">Most edits</option>
                  <option value="alpha">A\u2013Z</option>
                </select>
                <button class="memory-toolbar-btn" id="doclib-tidy-btn" title="Tidy: remove empty / junk / duplicate documents">Tidy</button>
                <button class="memory-toolbar-btn" id="doclib-select-btn" title="Select documents">Select</button>
              </div>
              <input type="text" id="doclib-search" placeholder="Search titles &amp; content\u2026" class="memory-search-input" />
              <div id="doclib-chips" class="doclib-lang-chips"></div>
            </div>
            <input type="file" id="doclib-file-input" multiple style="display:none" />
            <div id="doclib-bulk-bar" class="memory-bulk-bar hidden" style="margin-bottom:5px;">
              <label class="memory-bulk-check-all" style="position:relative;top:0px;left:1px;"><input type="checkbox" id="doclib-select-all" /> All</label>
              <span id="doclib-selected-count">0 Selected</span>
              <button id="doclib-bulk-actions" class="memory-toolbar-btn" style="position:relative;top:-2px;margin-left:auto;"><svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-1px;margin-right:3px;"><line x1="8" y1="6" x2="21" y2="6"/><line x1="8" y1="12" x2="21" y2="12"/><line x1="8" y1="18" x2="21" y2="18"/><line x1="3" y1="6" x2="3.01" y2="6"/><line x1="3" y1="12" x2="3.01" y2="12"/><line x1="3" y1="18" x2="3.01" y2="18"/></svg>Actions <span style="opacity:0.55;font-size:9px;">&#9660;</span></button>
              <button id="doclib-bulk-delete" class="memory-toolbar-btn danger" title="Delete selected documents" disabled style="position:relative;top:-2px;"><svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-1px;margin-right:3px;"><polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 01-2 2H7a2 2 0 01-2-2V6m3 0V4a2 2 0 012-2h4a2 2 0 012 2v2"/><line x1="10" y1="11" x2="10" y2="17"/><line x1="14" y1="11" x2="14" y2="17"/></svg>Delete</button>
              <button id="doclib-bulk-cancel" class="memory-toolbar-btn" title="Cancel (Esc)" style="margin-left:4px;margin-right:4px;padding:3px 6px;position:relative;top:-2px;"><svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg></button>
            </div>
            <div class="doclib-grid" id="doclib-grid"></div>
            <button class="doclib-load-more" id="doclib-load-more" style="display:none">Load more</button>
          </div>
        </div>
      </div>
    `;
}

function _setupModalDrag(modal) {
  const content = modal.querySelector('.modal-content');
  const header = modal.querySelector('.modal-header');
  if (!content || !header) return;

  try {
    const saved = JSON.parse(localStorage.getItem('doclib-pos'));
    if (saved && saved.fullscreen) {
      localStorage.removeItem('doclib-pos');
    } else if (saved && saved.left && saved.top) {
      content.style.position = 'fixed';
      content.style.left = saved.left;
      content.style.top = saved.top;
      content.style.margin = '0';
      requestAnimationFrame(() => {
        const r = content.getBoundingClientRect();
        if (r.right > window.innerWidth) content.style.left = Math.max(0, window.innerWidth - r.width - 8) + 'px';
        if (r.bottom > window.innerHeight) content.style.top = Math.max(0, window.innerHeight - r.height - 8) + 'px';
        if (r.left < 0) content.style.left = '8px';
        if (r.top < 0) content.style.top = '8px';
      });
    }
  } catch {}

  const FS_CLASS = 'doclib-fullscreen';
  const enterFullscreen = () => {
    if (modal.classList.contains(FS_CLASS)) return;
    modal.classList.add(FS_CLASS);
    content.style.position = 'fixed';
    content.style.left = '0';
    content.style.top = '0';
    content.style.right = '0';
    content.style.bottom = '0';
    content.style.width = '100vw';
    content.style.maxWidth = '100vw';
    content.style.height = '100vh';
    content.style.maxHeight = '100vh';
    content.style.borderRadius = '0';
    content.style.margin = '0';
    content.style.transform = 'none';
    try { localStorage.setItem('doclib-pos', JSON.stringify({ fullscreen: true })); } catch {}
  };
  const exitFullscreen = (cx, cy) => {
    if (!modal.classList.contains(FS_CLASS)) return;
    modal.classList.remove(FS_CLASS);
    content.style.width = '';
    content.style.maxWidth = '';
    content.style.height = '';
    content.style.maxHeight = '';
    content.style.borderRadius = '';
    content.style.right = '';
    content.style.bottom = '';
    const r0 = content.getBoundingClientRect();
    const w = r0.width || Math.min(900, window.innerWidth * 0.92);
    content.style.left = Math.max(8, cx - w / 2) + 'px';
    content.style.top = Math.max(8, cy - 20) + 'px';
  };

  makeWindowDraggable(modal, {
    content,
    header,
    fsClass: FS_CLASS,
    skipSelector: '.modal-close',
    onEnterFullscreen: enterFullscreen,
    onExitFullscreen: exitFullscreen,
    enableFullscreen: false,
    onDragEnd: () => {
      try { localStorage.setItem('doclib-pos', JSON.stringify({ left: content.style.left, top: content.style.top })); } catch {}
    },
  });
}

export function openLibrary(opts) {
  if (_libraryOpen) {
    // Recover from stuck state: swipe-to-dismiss in ui.js adds .hidden without
    // calling closeLibrary, so _libraryOpen can stay true when modal is gone.
    const existing = document.getElementById('doclib-modal');
    if (!existing || existing.classList.contains('hidden')) {
      if (existing) existing.remove();
      _libraryOpen = false;
    } else {
      return;
    }
  }
  _libraryOpen = true;

  const modal = document.createElement('div');
  modal.className = 'modal';
  modal.id = 'doclib-modal';
  modal.innerHTML = _buildLibraryModalHtml();
  document.body.appendChild(modal);

  modal.querySelectorAll('#doclib-chats-sort, #doclib-arc-sort, #doclib-research-sort, #doclib-sort')
    .forEach(enhanceLibrarySortSelect);
  modal.addEventListener('click', (event) => {
    if (event.target.closest('.library-sort-picker')) return;
    closeLibrarySortMenus(modal);
  });

  _setupModalDrag(modal);

  document.getElementById('doclib-close').addEventListener('click', closeLibrary);

  const getApiBase = () => API_BASE;
  const esc = (s) => (_esc ? _esc(s) : uiModule.esc(String(s || '')));

  const documentActions = createDocumentActions({
    getApiBase,
    getDocs: () => _getDocs(),
    isOpen: () => _isOpenFn(),
    loadDocument: (id) => _loadDocument(id),
    prepareDocumentOpen: (sid) => _prepareDocumentOpen?.(sid),
    switchToDoc: (id) => _switchToDoc(id),
    openPanel: () => _openPanel(),
    addDocToTabs: (doc, sid) => _addDocToTabs(doc, sid),
    syncDocIndicator: () => _syncDocIndicator(),
    closeLibrary,
    sessionModule,
    uiModule,
  });

  const documentsView = createDocumentsView({
    getApiBase,
    esc,
    uiModule,
    sessionModule,
    langIcon,
    maybeCascadeGrid: _maybeCascadeGrid,
    actions: documentActions,
    getCreateDocument: () => _createDocument,
    getNewDocument: () => _newDocument,
    openPanel: () => _openPanel(),
    closeLibrary,
  });
  _activeDocumentsView = documentsView;
  documentsView.resetForOpen();

  let archiveView = null;

  const chatsView = createChatsView({
    getApiBase,
    esc,
    uiModule,
    sessionModule,
    markdownModule,
    maybeCascadeGrid: _maybeCascadeGrid,
    closeLibrary,
    onRefreshArchive: () => archiveView?.load(),
    pageSize: 20,
  });

  const researchView = createResearchView({
    getApiBase,
    esc,
    uiModule,
    markdownModule,
    maybeCascadeGrid: _maybeCascadeGrid,
    closeLibrary,
    onRefreshArchive: () => archiveView?.load(),
    pageSize: 20,
  });

  archiveView = createArchiveView({
    getApiBase,
    esc,
    uiModule,
    sessionModule,
    maybeCascadeGrid: _maybeCascadeGrid,
    toggleChatPreview: (card, session) => chatsView.togglePreview(card, session),
    toggleResearchPreview: (card, item) => researchView.togglePreview(card, item),
    copyChatById: (sessionId) => copyChatById(sessionId, { getApiBase, uiModule }),
    importDocument: (doc, importOpts) => documentActions.importDocument(doc, importOpts),
    pageSize: 20,
  });

  chatsView.bindEvents();
  archiveView.bindEvents();
  researchView.bindEvents();
  documentsView.bindEvents(modal);

  // Tab switching: Chats / Documents / Archive / Research
  let _activeLibTab = (opts && opts.tab) || 'documents';
  const tabBtns = modal.querySelectorAll('[data-doclib-tab]');
  const tabPanels = modal.querySelectorAll('[data-doclib-panel]');

  function switchLibTab(tab) {
    _activeLibTab = tab;
    tabBtns.forEach(b => b.classList.toggle('active', b.dataset.doclibTab === tab));
    tabPanels.forEach(p => {
      p.style.display = p.dataset.doclibPanel === tab ? 'flex' : 'none';
    });
    const hdr = _TAB_HEADERS[tab];
    if (hdr) {
      const ico = document.getElementById('doclib-header-icon');
      const txt = document.getElementById('doclib-header-text');
      if (ico) ico.innerHTML = hdr.svg;
      if (txt) txt.textContent = hdr.label;
    }
    if (tab === 'chats') chatsView.load();
    else if (tab === 'archive') archiveView.load();
    else if (tab === 'research') researchView.load();
  }

  tabBtns.forEach(btn => {
    btn.addEventListener('click', () => switchLibTab(btn.dataset.doclibTab));
  });

  switchLibTab(_activeLibTab);

  // Close on click outside modal content
  modal.addEventListener('click', (e) => {
    if (uiModule.isTouchInsideModal()) return;
    if (e.target === modal) closeLibrary();
  });

  // Escape key
  _libraryEscHandler = (e) => {
    if (e.key === 'Escape') {
      const expanded = document.querySelector('#doclib-grid .doclib-card-expanded');
      if (expanded) {
        documentsView.collapseExpandedCard(expanded);
      } else {
        closeLibrary();
      }
    }
  };
  document.addEventListener('keydown', _libraryEscHandler);

  const btn = document.getElementById('tool-doclib-btn');
  if (btn) btn.classList.add('active');

  documentsView.fetchDocuments(false);
  const searchInput = document.getElementById('doclib-search');
  if (window.innerWidth >= 768 && searchInput) searchInput.focus();
}

export function closeLibrary() {
  if (!_libraryOpen) return;
  _libraryOpen = false;
  _activeDocumentsView?.cleanupOnClose();
  _activeDocumentsView = null;

  const modal = document.getElementById('doclib-modal');
  if (modal) {
    const content = modal.querySelector('.modal-content, .doclib-modal-content');
    if (content) {
      content.classList.add('modal-closing');
      content.addEventListener('animationend', () => modal.remove(), { once: true });
      setTimeout(() => { if (modal.parentElement) modal.remove(); }, 250);
    } else {
      modal.remove();
    }
  }

  if (_libraryEscHandler) {
    document.removeEventListener('keydown', _libraryEscHandler);
    _libraryEscHandler = null;
  }

  const btn = document.getElementById('tool-doclib-btn');
  if (btn) btn.classList.remove('active');
}

export function isLibraryOpen() {
  return _libraryOpen;
}
