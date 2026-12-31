import { effectiveTemperature, temperatureHint } from './sessionTemperature.js';
// static/js/chat.js

/**
 * Main chat functionality - message handling and streaming
 */
// ES6 module — IIFE removed

import Storage from './storage.js';
import uiModule from './ui.js?v=20261221smoothscroll1';
import sessionModule from './sessions.js';
import chatRenderer, { renderToolIcon, noteEditCommandHtml, linkifyEmailReferences } from './chatRenderer.js?v=20261231settingslink1';
import { generatedImageResult } from './generatedImageResult.js';
import chatStream from './chatStream.js?v=20261103imagefix1';
import { addAITTSButton } from './tts-ai.js?v=20261105ttsscroll1';
import markdownModule from './markdown.js?v=20261231settingslink1';
import spinnerModule from './spinner.js';
import presetsModule from './presets.js?v=20260908personaname1';
import fileHandlerModule from './fileHandler.js?v=20260909mobileattachmentedit1';
import searchModule from './search.js';
import documentModule from './document.js?v=20261202recipientdraft2';
import * as emailInbox from './emailInbox.js?v=20261231onename';
import codeRunnerModule from './codeRunner.js?v=20260831richtexttools91';
import slashCommands, { initSlashCommands, isCommand, handleSlashCommand, handleSetupInput, handleSetupWizard, typewriterInto } from './slashCommands.js?v=20261231onename';
import createResearchSynapse from './researchSynapse.js?v=20260910roundlabels2';
import { createStreamRenderer } from './streamingRenderer.js';
import { createTurnRendering, startsContinuationRound } from './turnRendering.js?v=20261104searxngkeep1';
import { wireArrowUpRecall, getUserMessagesFromChatHistory } from './composerArrowUpRecall.js?v=20260714promptrecall';
import {
  createIncrementalDisplayProjector,
  createLiveThinkingThrottle,
  createThinkingAnalysisGate,
  stripLiveThinkingTags,
} from './liveThinkingThrottle.js';
import {
  applyModelMetricsState,
  applyModelRouteEventState,
  inheritModelRouteState,
} from './chatModelProvenance.js';
import { createTerminalStreamError, isRecoverableStreamError } from './chatStreamErrors.js';
import { providerLabel, providerBillingUrl } from './providers.js';
import settingsModule from './settings.js?v=20261231onename';
import { loadPanel } from './panels.js?v=20261130wsdefault1';
import { invalidateSettings } from './appConfig.js';

  const RESEARCH_TIMEOUT_MS = 360000;
  const DEFAULT_TIMEOUT_MS = 120000;
  const RUN_ID_ABORT_GRACE_MS = 2000; // timeout waits this long for a run-id header before hard-aborting
  const RESEARCH_SVG = '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="8"/><path d="M21 21l-4.35-4.35"/></svg>';

  // Inline chat images share the editor's 8192px dimension ceiling, with a
  // conservative 16MP budget for its multiple canvas surfaces. No blob URLs are
  // needed here: chat previews use server-authorized upload references.
  const _MAX_DATA_URL_LENGTH = 10 * 1024 * 1024;
  const _MAX_INLINE_BYTES = 7 * 1024 * 1024;
  const _MAX_IMAGE_DIMENSION = 8192;
  const _MAX_IMAGE_PIXELS = 16 * 1024 * 1024;
  let _inlineRasterCache = null; // One bounded source; repeated actions reuse its decode.

  function _imageDimensionsAllowed(width, height) {
    return width > 0 && height > 0 && width <= _MAX_IMAGE_DIMENSION &&
      height <= _MAX_IMAGE_DIMENSION && width * height <= _MAX_IMAGE_PIXELS;
  }

  function _rasterDimensions(bytes, mime) {
    const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    const ascii = (offset, text) => [...text].every((char, i) => bytes[offset + i] === char.charCodeAt(0));
    if (mime === 'image/png' && bytes.length >= 33 &&
        bytes[0] === 137 && ascii(1, 'PNG\r\n\x1a\n') && view.getUint32(8) === 13 && ascii(12, 'IHDR')) {
      return [view.getUint32(16), view.getUint32(20)];
    }
    if (mime === 'image/gif' && bytes.length >= 13 && (ascii(0, 'GIF87a') || ascii(0, 'GIF89a'))) {
      return [view.getUint16(6, true), view.getUint16(8, true)];
    }
    if (mime === 'image/jpeg' && bytes[0] === 255 && bytes[1] === 216) {
      let pos = 2;
      while (pos + 4 <= bytes.length) {
        if (bytes[pos++] !== 255) return null;
        while (bytes[pos] === 255) pos++;
        const marker = bytes[pos++];
        if (marker === 218 || marker === 217) break;
        if (marker === 1 || (marker >= 208 && marker <= 215)) continue;
        if (pos + 2 > bytes.length) return null;
        const size = view.getUint16(pos);
        if (size < 2 || pos + size > bytes.length) return null;
        if (marker >= 192 && marker <= 207 && ![196, 200, 204].includes(marker) && size >= 8) {
          return [view.getUint16(pos + 5), view.getUint16(pos + 3)];
        }
        pos += size;
      }
    }
    if (mime === 'image/webp' && bytes.length >= 30 && ascii(0, 'RIFF') &&
        view.getUint32(4, true) + 8 === bytes.length && ascii(8, 'WEBP')) {
      if (ascii(12, 'VP8X')) return [1 + bytes[24] + (bytes[25] << 8) + (bytes[26] << 16), 1 + bytes[27] + (bytes[28] << 8) + (bytes[29] << 16)];
      if (ascii(12, 'VP8L') && bytes[20] === 47) return [1 + ((bytes[21] | (bytes[22] << 8)) & 16383), 1 + (((bytes[22] >> 6) | (bytes[23] << 2) | (bytes[24] << 10)) & 16383)];
      if (ascii(12, 'VP8 ') && bytes[23] === 157 && bytes[24] === 1 && bytes[25] === 42) return [view.getUint16(26, true) & 16383, view.getUint16(28, true) & 16383];
    }
    return null;
  }

  function _inlineRaster(url) {
    if (_inlineRasterCache?.url === url) return _inlineRasterCache;
    const result = { url, valid: false };
    _inlineRasterCache = result;
    if (url.length > _MAX_DATA_URL_LENGTH) return result;
    const match = /^data:(image\/(?:png|jpeg|jpg|webp|gif));base64,/i.exec(url);
    if (!match) return result;
    const payload = url.slice(match[0].length);
    if (!payload || payload.length % 4 || !/^[A-Za-z0-9+/]*={0,2}$/.test(payload)) return result;
    const padding = payload.endsWith('==') ? 2 : payload.endsWith('=') ? 1 : 0;
    const size = payload.length / 4 * 3 - padding;
    if (size > _MAX_INLINE_BYTES) return result;
    const alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/';
    if (padding && (alphabet.indexOf(payload[payload.length - padding - 1]) & (padding === 2 ? 15 : 3))) return result;
    try {
      const bytes = typeof Uint8Array.fromBase64 === 'function' ? Uint8Array.fromBase64(payload) : (() => {
        const binary = atob(payload); const array = new Uint8Array(binary.length);
        for (let i = 0; i < binary.length; i++) array[i] = binary.charCodeAt(i);
        return array;
      })();
      const mime = match[1].toLowerCase().replace('image/jpg', 'image/jpeg');
      const dimensions = _rasterDimensions(bytes, mime);
      if (!dimensions || !_imageDimensionsAllowed(...dimensions)) return result;
      Object.assign(result, { valid: true, bytes, mime, dimensions });
    } catch (_) {}
    return result;
  }

  // This synchronous guard rejects untrusted references before any fetch/decode.
  // Inline images additionally require a successful browser decode before launch.
  function _isAuthorizedImageUrl(url) {
    if (!url || typeof url !== 'string') return false;
    const trimmed = url.trim();
    if (trimmed.startsWith('data:')) return _inlineRaster(trimmed).valid;
    if (!trimmed || trimmed.startsWith('blob:') || trimmed.startsWith('//')) return false;
    try {
      const base = window.location.origin;
      const parsed = new URL(trimmed, base);
      return parsed.origin === base && !parsed.search && !parsed.hash &&
        /^\/api\/(?:upload|gallery)\/[A-Za-z0-9_\-]+(?:\.[a-zA-Z0-9]+)?$/.test(parsed.pathname);
    } catch (_) { return false; }
  }

  async function _validateInlineImage(url) {
    const raster = _inlineRaster(url.trim());
    if (!raster.valid) return false;
    if (!raster.decoded) raster.decoded = (async () => {
      try {
        const image = await createImageBitmap(new Blob([raster.bytes], { type: raster.mime }));
        try {
          return _imageDimensionsAllowed(image.width, image.height) &&
            image.width * image.height === raster.dimensions[0] * raster.dimensions[1];
        } finally { image.close(); }
      } catch (_) { return false; }
      finally { raster.bytes = null; }
    })();
    return raster.decoded;
  }

  // Find the specific user message that originated the turn containing container.
  function _findOriginatingUserMessage(container) {
    if (!container) return null;
    let curr = container.previousElementSibling;
    while (curr) {
      if (curr.classList && curr.classList.contains('msg-user')) {
        return curr;
      }
      curr = curr.previousElementSibling;
    }
    const box = document.getElementById('chat-history');
    if (box && box.contains(container)) {
      const all = Array.from(box.querySelectorAll('.msg, .agent-thread, .ai-msg-wrap, .round-holder'));
      const idx = all.findIndex((el) => el === container || el.contains(container));
      if (idx > 0) {
        for (let i = idx - 1; i >= 0; i--) {
          if (all[i].classList && all[i].classList.contains('msg-user')) {
            return all[i];
          }
        }
      }
    }
    return null;
  }

  // Resolve the image attached to the exact turn associated with container / action.
  // Never falls back to unrelated images from earlier conversation turns.
  function _attachedImageForTurn(container, action) {
    const explicitId = action && (action.imageId || action.image_id || action.fileId || action.file_id);
    if (explicitId && typeof explicitId === 'string' && /^[A-Za-z0-9_\-]+(?:\.[A-Za-z0-9]+)?$/.test(explicitId)) {
      return (API_BASE || '') + '/api/upload/' + explicitId;
    }
    const explicitUrl = action && (action.imageUrl || action.image_url);
    if (explicitUrl) return _isAuthorizedImageUrl(explicitUrl) ? explicitUrl : null;

    const userMsg = _findOriginatingUserMessage(container);
    if (!userMsg) return null;

    const previews = userMsg.querySelectorAll(
      '.attach-image-preview[data-file-id], .attach-card[data-file-id]'
    );
    for (let i = previews.length - 1; i >= 0; i--) {
      const fid = previews[i].dataset ? previews[i].dataset.fileId : null;
      if (fid && /^[A-Za-z0-9_\-]+(?:\.[A-Za-z0-9]+)?$/.test(fid)) {
        return (API_BASE || '') + '/api/upload/' + fid;
      }
      const img = previews[i].querySelector('img');
      const src = img ? (img.getAttribute('src') || '') : '';
      if (_isAuthorizedImageUrl(src)) return src;
    }

    const imgs = userMsg.querySelectorAll('.attach-image-preview img, .attach-card img');
    for (let i = imgs.length - 1; i >= 0; i--) {
      const src = imgs[i].getAttribute('src') || '';
      if (_isAuthorizedImageUrl(src)) return src;
    }

    return null;
  }

  function _currentAttachedImageUrl(container, action) {
    return _attachedImageForTurn(container, action);
  }

  function _notifyError(msg) {
    try {
      if (uiModule && typeof uiModule.showError === 'function') {
        uiModule.showError(msg);
        return;
      }
    } catch (_) {}
    console.warn('[chat]', msg);
  }

  // Render the one-click "Open in editor & apply" button on a photo-edit reply
  // that had no open editor (photo_editor_action kind 'open_and_apply').
  function renderPhotoEditorApplyButton(container, action) {
    if (!container || !action || action.kind !== 'open_and_apply') return;
    if (container.querySelector('.chat-open-in-editor-btn')) return;
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'chat-open-in-editor-btn';
    btn.textContent = 'Open in editor & apply';
    btn.style.cssText = 'margin-top:8px;padding:6px 12px;border-radius:6px;border:1px solid rgba(120,120,120,0.4);background:transparent;color:inherit;cursor:pointer;font:inherit;';
    btn.addEventListener('click', async () => {
      if (btn.disabled) return;
      btn.disabled = true;
      try {
        let imageUrl = _attachedImageForTurn(container, action);
        if (!imageUrl) {
          _notifyError('No attached photo found for this conversation turn.');
          btn.disabled = false;
          return;
        }

        if (!_isAuthorizedImageUrl(imageUrl)) {
          _notifyError('Unauthorized or invalid image reference.');
          btn.disabled = false;
          return;
        }

        if (imageUrl.trim().startsWith('data:') && !await _validateInlineImage(imageUrl)) {
          _notifyError('Invalid or oversized image attachment.');
          return;
        }
        // Gallery references name an owner-scoped metadata resource, not image bytes.
        if (!imageUrl.trim().startsWith('data:') && new URL(imageUrl, window.location.origin).pathname.startsWith('/api/gallery/')) {
          const response = await fetch(imageUrl, { credentials: 'same-origin' });
          if (!response.ok) { _notifyError('The gallery image is unavailable.'); return; }
          const image = await response.json();
          const source = new URL(image.url || '', window.location.origin);
          if (source.origin !== window.location.origin || source.search || source.hash ||
              !/^\/api\/generated-image\/[A-Za-z0-9_.-]+$/.test(source.pathname)) {
            _notifyError('Invalid gallery image reference.'); return;
          }
          imageUrl = source.href;
        }

        // Verify attachment is accessible and authorized on the server before launching editor
        if (imageUrl.includes('/api/upload/')) {
          try {
            const probe = await fetch(imageUrl, { method: 'HEAD' });
            if (!probe.ok) {
              if (probe.status === 404 || probe.status === 410) {
                _notifyError('The attached image is no longer available or upload has expired.');
              } else if (probe.status === 401 || probe.status === 403) {
                _notifyError('You are not authorized to edit this attached image.');
              } else {
                _notifyError('Could not verify image attachment authorization.');
              }
              btn.disabled = false;
              return;
            }
          } catch (_) {
            _notifyError('Could not verify image attachment authorization.');
            btn.disabled = false;
            return;
          }
        }

        if (typeof window.gePhotoEditorApply !== 'function') {
          await import('/static/js/galleryEditor.js?v=20261130qetoolenter1');
        }
        await window.gePhotoEditorApply({
          imageId: (action && (action.imageId || action.image_id)) || null,
          imageUrl,
          prompt: action.prompt || '',
          displayName: 'Chat edit',
        });
      } catch (err) {
        console.error('[chat] open_and_apply failed', err);
        _notifyError('Failed to apply edit: ' + (err.message || err));
      } finally {
        btn.disabled = false;
      }
    });
    container.appendChild(btn);
  }

  if (typeof window !== 'undefined') {
    window.__chatPhotoEditorTestHooks = {
      _isAuthorizedImageUrl,
      _findOriginatingUserMessage,
      _attachedImageForTurn,
      renderPhotoEditorApplyButton,
    };
  }

  let API_BASE = '';
  let currentAbort = null;
  let isStreaming = false;
  // Continuous stall watchdog: while streaming, if the SSE stream produces
  // NOTHING for STALL_THRESHOLD_MS (no deltas, no tool heartbeat — tools beat
  // every 2s, so a full minute of silence means it's genuinely stuck or the
  // model quietly stopped), surface a non-destructive "still working?" prompt
  // instead of silently hanging. Replaces relying only on the tab-refocus
  // recovery (which fired only on visibilitychange and silently reloaded).
  let _stallWatchdog = null;
  let _stallBannerShown = false;
  const STALL_THRESHOLD_MS = 60000;
  let _sendInFlight = false;   // covers the window from click → streaming start
  let _agentSearchPreviewShown = false;
  let _displayOverride = null; // Override visible user bubble text (hides injected prompts)
  let _hideUserBubble = false; // Skip user bubble entirely (e.g. continue after stop)
  // The user bubble a regenerate keeps on screen. Its resubmitted message is
  // a new DB row, so the saved id is attached here.
  let _regenKeptUserBubble = null;
  let _contextHeaderSeq = 0;
  let _contextHeaderData = null;
  let _contextHeaderBound = false;
  let _contextHeaderAnchorEl = null;
  let _contextHeaderPopupCleanup = null;
  let _pendingToolApproval = null;
  const _selectedNoteIdsBySession = new Map();
  let _pendingSelectedNoteIds = [];
  let _lastPrivateBrowserUrl = '';
  function _isPrivateBrowserTool(tool) {
    const name = String(tool || '').toLowerCase();
    return name === 'private_browser'
      || name.includes('private_browser')
      || name.includes('builtin_browser')
      || name.startsWith('browser_')
      || name.includes('__browser_');
  }

  function _isWebFetchTool(tool) {
    const name = String(tool || '').toLowerCase();
    return name === 'web_fetch' || name.endsWith('web_fetch') || name.includes('__web_fetch');
  }

  function _privateBrowserActionLabel(command) {
    const raw = String(command || '').trim();
    if (!raw) return 'running';
    try {
      const parsed = JSON.parse(raw);
      const action = String(parsed && parsed.action || '').trim();
      if (action) {
        const target = parsed.url || parsed.selector || parsed.target || parsed.key || '';
        return target ? `${action}: ${String(target).slice(0, 90)}` : action;
      }
      if (parsed && typeof parsed.url === 'string' && parsed.url) {
        return `open: ${parsed.url.slice(0, 90)}`;
      }
    } catch (_) {}
    return raw.slice(0, 110);
  }

  const _PRIVATE_BROWSER_MOUSE_ICON = '<svg class="private-browser-preview-mouse" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="6" y="3" width="12" height="18" rx="6"/><path d="M12 3v6"/></svg>';
  function _privateBrowserStatusHtml(command, url) {
    const target = String(url || '').trim();
    if (target) return uiModule.esc(`open: ${target}`);
    return uiModule.esc(_privateBrowserActionLabel(command));
  }

  function _privateBrowserUrlFromCommand(command) {
    const raw = String(command || '').trim();
    if (!raw) return '';
    try {
      const parsed = JSON.parse(raw);
      if (parsed && typeof parsed.url === 'string' && parsed.url) return parsed.url;
      const commands = Array.isArray(parsed && parsed.commands) ? parsed.commands : [];
      for (const item of commands) {
        if (Array.isArray(item) && String(item[0] || '').toLowerCase() === 'open' && item[1]) return String(item[1]);
        if (item && typeof item === 'object' && String(item.action || '').toLowerCase() === 'open' && item.url) return String(item.url);
      }
    } catch (_) {}
    return '';
  }

  function _mountPrivateBrowserSpinner(emptyEl) {
    const slot = emptyEl?.querySelector?.('.private-browser-preview-spinner');
    if (!slot || slot.dataset.whirlpoolMounted === '1') return;
    slot.dataset.whirlpoolMounted = '1';
    try {
      const wp = spinnerModule.createWhirlpool(13);
      wp.element.style.cssText = 'width:13px;height:13px;margin:0;';
      slot.replaceChildren(wp.element);
      slot._spinner = wp;
    } catch (_) {}
  }

  function _mountPrivateBrowserSpinners(root) {
    (root || document).querySelectorAll?.('.private-browser-preview-empty')?.forEach(_mountPrivateBrowserSpinner);
  }

  function _privateBrowserPreviewHtml(command, screenshot, fallbackUrl = '') {
    const screenshotSrc = chatRenderer.safeToolScreenshotSrc(screenshot);
    const url = _privateBrowserUrlFromCommand(command) || String(fallbackUrl || _lastPrivateBrowserUrl || '');
    const urlAttr = url ? ` data-browser-url="${uiModule.esc(url)}" title="Open ${uiModule.esc(url)}"` : '';
    const imgHtml = screenshotSrc
      ? `<img class="private-browser-preview-img" src="${uiModule.esc(screenshotSrc)}" alt="Browser screenshot" />`
      : '<div class="private-browser-preview-empty"><span>Browsing…</span><span class="private-browser-preview-spinner" aria-hidden="true"></span></div><img class="private-browser-preview-img" alt="Browser screenshot" />';
    const html = `<div class="private-browser-preview${screenshotSrc ? '' : ' folded'}"${urlAttr}><div class="private-browser-preview-header"><span class="private-browser-preview-title">Browser</span><span class="private-browser-preview-status">${_privateBrowserStatusHtml(command, url)}</span><button type="button" class="private-browser-preview-fold" title="Open browser page" aria-label="Open browser page">${_PRIVATE_BROWSER_MOUSE_ICON}</button></div><div class="private-browser-preview-frame">${imgHtml}</div></div>`;
    setTimeout(() => _mountPrivateBrowserSpinners(document), 0);
    return html;
  }

  function _ensurePrivateBrowserPreview(contentEl) {
    const host = contentEl || (typeof currentToolBubble !== 'undefined' && currentToolBubble
      ? currentToolBubble.querySelector('.agent-thread-content')
      : null);
    if (!host) return null;
    let root = host.querySelector('.private-browser-preview');
    if (root) {
      return {
        root,
        status: root.querySelector('.private-browser-preview-status'),
        empty: root.querySelector('.private-browser-preview-empty'),
        img: root.querySelector('.private-browser-preview-img'),
      };
    }
    root = document.createElement('div');
    root.className = 'private-browser-preview folded';
    root.innerHTML = `
      <div class="private-browser-preview-header">
        <span class="private-browser-preview-title">Browser</span>
        <span class="private-browser-preview-status"></span>
        <button type="button" class="private-browser-preview-fold" title="Open browser page" aria-label="Open browser page">${_PRIVATE_BROWSER_MOUSE_ICON}</button>
      </div>
      <div class="private-browser-preview-frame">
        <div class="private-browser-preview-empty"><span>Browsing…</span><span class="private-browser-preview-spinner" aria-hidden="true"></span></div>
        <img class="private-browser-preview-img" alt="Browser screenshot" />
      </div>
    `;
    host.appendChild(root);
    _mountPrivateBrowserSpinners(root);
    return {
      root,
      status: root.querySelector('.private-browser-preview-status'),
      empty: root.querySelector('.private-browser-preview-empty'),
      img: root.querySelector('.private-browser-preview-img'),
    };
  }

  function _showPrivateBrowserPreview(command, contentEl) {
    const preview = _ensurePrivateBrowserPreview(contentEl);
    if (!preview || !preview.root) return;
    if (preview.root) preview.root.classList.add('folded');
    const url = _privateBrowserUrlFromCommand(command);
    if (url) {
      _lastPrivateBrowserUrl = url;
      preview.root.dataset.browserUrl = url;
      preview.root.title = `Open ${url}`;
    } else if (_lastPrivateBrowserUrl) {
      preview.root.dataset.browserUrl = _lastPrivateBrowserUrl;
      preview.root.title = `Open ${_lastPrivateBrowserUrl}`;
    }
    if (preview.status) preview.status.innerHTML = _privateBrowserStatusHtml(command, preview.root.dataset.browserUrl || '');
    if (preview.empty) preview.empty.hidden = !!(preview.img && preview.img.getAttribute('src'));
    _mountPrivateBrowserSpinner(preview.empty);
  }

  function _updatePrivateBrowserPreview(json, contentEl) {
    if (!json) return;
    if (!_isPrivateBrowserTool(json.tool) && !(_isWebFetchTool(json.tool) && json.screenshot)) return;
    const preview = _ensurePrivateBrowserPreview(contentEl);
    if (!preview || !preview.root) return;
    if (preview.root) preview.root.classList.add('folded');
    const url = _privateBrowserUrlFromCommand(json.command || '');
    if (url) {
      _lastPrivateBrowserUrl = url;
      preview.root.dataset.browserUrl = url;
      preview.root.title = `Open ${url}`;
    } else if (_lastPrivateBrowserUrl) {
      preview.root.dataset.browserUrl = _lastPrivateBrowserUrl;
      preview.root.title = `Open ${_lastPrivateBrowserUrl}`;
    }
    if (preview.status) preview.status.innerHTML = _privateBrowserStatusHtml(json.command || '', preview.root.dataset.browserUrl || '');
    const screenshotSrc = chatRenderer.safeToolScreenshotSrc(json.screenshot);
    if (!screenshotSrc) {
      return;
    }
    if (preview.img) {
      preview.img.onload = () => {
        if (preview.img && preview.img.naturalWidth > 0) {
          preview.root.classList.remove('folded');
        }
      };
      preview.img.onerror = () => {
        if (preview.root) preview.root.classList.add('folded');
      };
      preview.img.src = screenshotSrc;
      preview.img.hidden = false;
      if (preview.img.complete && preview.img.naturalWidth > 0) {
        preview.root.classList.remove('folded');
      }
    }
    if (preview.empty) preview.empty.hidden = true;
  }

  function _submitToolApprovalWhenIdle(approvalId) {
    if (
      !_pendingToolApproval
      || _pendingToolApproval.approval_id !== approvalId
    ) return;
    if (isStreaming || _sendInFlight) {
      setTimeout(() => _submitToolApprovalWhenIdle(approvalId), 120);
      return;
    }
    const input = document.getElementById('message');
    if (input) {
      _pendingToolApproval.draft = input.value || '';
    }
    const sendButton = document.querySelector('.send-btn');
    if (sendButton) sendButton.click();
  }

  document.addEventListener('odysseus:tool-approval', (event) => {
    const detail = event && event.detail ? event.detail : {};
    const decision = String(detail.decision || '').toLowerCase();
    if (!detail.approval_id || !['approve', 'approve_task', 'deny'].includes(decision)) return;
    _pendingToolApproval = {
      approval_id: String(detail.approval_id),
      decision,
      document_id: String(detail.document_id || ''),
    };
    _submitToolApprovalWhenIdle(_pendingToolApproval.approval_id);
  });

  window.addEventListener('odysseus:notes-context-selected', (event) => {
    const noteIds = event.detail?.noteIds;
    if (!Array.isArray(noteIds) || noteIds.length === 0) return;

    const sessionId = sessionModule.getCurrentSessionId?.();
    if (!sessionId && !sessionModule.hasPendingChat?.()) {
      console.warn('Cannot attach Notes context: no active or pending chat');
      return;
    }

    if (sessionId) {
      _selectedNoteIdsBySession.set(sessionId, [...noteIds]);
    } else {
      _pendingSelectedNoteIds = [...noteIds];
    }
    if (event.detail) event.detail.accepted = true;
    _renderSelectedNotesIndicator(noteIds);
  });

  window.addEventListener('odysseus:session-changed', (event) => {
    const sessionId = event.detail?.sessionId;
    if (sessionId && event.detail?.materialized && _pendingSelectedNoteIds.length) {
      _selectedNoteIdsBySession.set(sessionId, _pendingSelectedNoteIds);
    }
    _pendingSelectedNoteIds = [];
    _renderSelectedNotesIndicator(
      sessionId ? (_selectedNoteIdsBySession.get(sessionId) || []) : []
    );
  });

  // A context card's x (features/notes/ui/contextStrip.js) takes that note
  // out of this chat's selection.
  window.addEventListener('odysseus:notes-context-remove', (event) => {
    const noteId = event.detail?.noteId;
    if (!noteId) return;
    const sessionId = sessionModule.getCurrentSessionId?.();
    const current = sessionId ? (_selectedNoteIdsBySession.get(sessionId) || []) : _pendingSelectedNoteIds;
    const next = current.filter(id => id !== noteId);
    if (sessionId) {
      if (next.length) _selectedNoteIdsBySession.set(sessionId, next);
      else _selectedNoteIdsBySession.delete(sessionId);
    } else {
      _pendingSelectedNoteIds = next;
    }
    _renderSelectedNotesIndicator(next);
  });

  document.getElementById('selected-notes-context-btn')?.addEventListener('click', () => {
    const sessionId = sessionModule.getCurrentSessionId?.();
    if (sessionId) {
      _selectedNoteIdsBySession.delete(sessionId);
    } else {
      _pendingSelectedNoteIds = [];
    }
    _renderSelectedNotesIndicator([]);
  });

  function _fmtContextNumber(n) {
    const v = Number(n || 0);
    return v ? v.toLocaleString() : '?';
  }

  function _contextColorClass(pct) {
    const n = Number(pct || 0);
    if (n >= 85) return 'danger';
    if (n >= 70) return 'warn';
    return '';
  }

  function _contextRingColor(pct) {
    const n = Number(pct || 0);
    if (n >= 85) return 'var(--red, #e06c75)';
    if (n >= 70) return '#ff9900';
    return 'var(--green, #98c379)';
  }

  function _contextRingMarkup(pct, { includeLabel = true, labelId = '' } = {}) {
    const value = Math.max(0, Math.min(100, Number(pct || 0)));
    const r = 6;
    const stroke = 1.5;
    const circ = 2 * Math.PI * r;
    const fill = circ * (value / 100);
    const label = value.toFixed(value >= 10 ? 0 : 1);
    const idAttr = labelId ? ` id="${labelId}"` : '';
    return `<svg width="14" height="14" viewBox="0 0 14 14" aria-hidden="true">
        <circle cx="7" cy="7" r="${r}" fill="none" stroke="var(--border, #333)" stroke-width="${stroke}" opacity="0.3"/>
        <circle cx="7" cy="7" r="${r}" fill="none" stroke="var(--ctx-stroke)" stroke-width="${stroke}"
          stroke-dasharray="${fill} ${circ - fill}" stroke-dashoffset="${circ * 0.25}"
          stroke-linecap="round" transform="rotate(-90 7 7)"/>
      </svg>${includeLabel ? `<span class="ctx-ring-pct"${idAttr}>${label}%</span>` : ''}`;
  }

  function _renderContextHeaderRing(pill, pct) {
    const value = Math.max(0, Math.min(100, Number(pct || 0)));
    pill.style.setProperty('--ctx-color', _contextRingColor(value));
    pill.innerHTML = _contextRingMarkup(value);
    if (false) {
    pill.innerHTML = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 0 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 0 1-2.83-2.83l.06-.06A1.65 1.65 0 0 0 4.68 15a1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 0 1 2.83-2.83l.06.06A1.65 1.65 0 0 0 9 4.68a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 0 1 2.83 2.83l-.06.06A1.65 1.65 0 0 0 19.4 9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/></svg>';
    }
  }

  function _clampAutoCompactThreshold(value) {
    const n = Number(value);
    if (!Number.isFinite(n)) return 85;
    return Math.max(50, Math.min(95, Math.round(n)));
  }

  // The selected notes show as cards above the composer, next to the chat's
  // own note (features/notes/ui/contextStrip.js); the old count chip stays
  // hidden.
  function _renderSelectedNotesIndicator(noteIds){
    const ids = Array.isArray(noteIds) ? [...noteIds] : [];
    window.dispatchEvent(new CustomEvent('odysseus:notes-context-changed', { detail: { noteIds: ids } }));
    const button = document.getElementById('selected-notes-context-btn');
    if (button) button.style.display = 'none';
  }
  function _liveSessionModule() {
    return (window.sessionModule && window.sessionModule.getCurrentSessionId)
      ? window.sessionModule
      : sessionModule;
  }

  async function _resolveCurrentSessionId({ adopt = false } = {}) {
    const sm = _liveSessionModule();
    const current = sm && sm.getCurrentSessionId && sm.getCurrentSessionId();
    if (current) return current;
    const activeRowId = document.querySelector('.list-item.active-session[data-session-id], .session-item.active[data-session-id]')?.dataset?.sessionId || '';
    const hashId = _hashSessionCandidate();
    const lastSelectedId = String(window.__odysseusLastSelectedSessionId || '').trim();
    const targetId = activeRowId || hashId || lastSelectedId;
    if (!targetId) {
      // New chats are deliberately held in memory until the first prompt.
      // Per-chat settings are still actionable before that prompt, so create
      // the pending session when a setting needs a real session id.
      if (adopt && sm?.hasPendingChat?.() && sm?.materializePendingSession) {
        try {
          await sm.materializePendingSession();
        } catch (_) {}
        return (sm.getCurrentSessionId && sm.getCurrentSessionId()) || '';
      }
      return '';
    }
    if (!adopt) return targetId;
    try {
      window.__odysseusComposerUserEdited = true;
      if (sm && sm.selectSession) {
        await sm.selectSession(targetId, { keepSidebar: true, showLoading: false });
      } else if (sm && sm.setCurrentSessionId) {
        sm.setCurrentSessionId(targetId);
      } else if (sessionModule && sessionModule.selectSession) {
        await sessionModule.selectSession(targetId, { keepSidebar: true, showLoading: false });
      }
    } catch (_) {}
    return (sm && sm.getCurrentSessionId && sm.getCurrentSessionId()) || targetId;
  }

  function _closeContextHeaderPopup() {
    _contextHeaderPopupCleanup?.();
    _contextHeaderPopupCleanup = null;
    const effort = document.getElementById('reasoning-effort-wrap');
    const effortHome = document.getElementById('reasoning-effort-home');
    if (effort && effortHome) {
      effort.querySelector('#reasoning-effort-menu')?.classList.add('hidden');
      effort.querySelector('#reasoning-effort-btn')?.setAttribute('aria-expanded', 'false');
      effortHome.appendChild(effort);
    }
    document.querySelectorAll('.chat-context-popup').forEach(el => el.remove());
    const pill = document.getElementById('chat-context-pill');
    if (pill) pill.classList.remove('open');
    const meta = document.getElementById('current-meta');
    if (meta) meta.classList.remove('open');
    _contextHeaderAnchorEl = null;
  }

  function _positionContextHeaderPopup(popup, anchorEl) {
    const anchor = anchorEl || document.getElementById('chat-context-pill') || document.getElementById('current-meta');
    if (!anchor) return;
    const rect = anchor.getBoundingClientRect();
    popup.style.top = `${Math.round(rect.bottom + 8)}px`;
    popup.style.left = `${Math.round(rect.left + (rect.width / 2) - 119)}px`;
    document.body.appendChild(popup);
    const pRect = popup.getBoundingClientRect();
    if (pRect.left < 8) popup.style.left = '8px';
    if (pRect.right > window.innerWidth - 8) popup.style.left = `${Math.max(8, window.innerWidth - pRect.width - 8)}px`;
    if (pRect.bottom > window.innerHeight - 8) popup.style.top = `${Math.max(8, rect.top - pRect.height - 8)}px`;
  }

  function _showContextHeaderPopup(anchorEl = null) {
    const pill = document.getElementById('chat-context-pill');
    if (!pill || pill.hidden || !_contextHeaderData) return;
    const wasOpen = pill.classList.contains('open');
    const sameAnchor = anchorEl && _contextHeaderAnchorEl === anchorEl;
    if (wasOpen && (!anchorEl || sameAnchor)) return;
    _closeContextHeaderPopup();
    _contextHeaderAnchorEl = anchorEl || pill;

    const d = _contextHeaderData;
    const pct = Number(d.context_percent || 0);
    const colorClass = _contextColorClass(pct);
    const modelShort = String(d.model || 'Unknown').split('/').pop();
    const popup = document.createElement('div');
    popup.className = `chat-context-popup ${colorClass}`.trim();

    const title = document.createElement('div');
    title.className = 'chat-context-popup-title';
    title.textContent = 'Chat Context';
    popup.appendChild(title);

    const bar = document.createElement('div');
    bar.className = 'chat-context-popup-bar';
    const fill = document.createElement('div');
    fill.className = 'chat-context-popup-fill';
    fill.style.width = `${Math.min(100, Math.max(0, pct))}%`;
    bar.appendChild(fill);
    popup.appendChild(bar);

    const rows = [
      ['Used', `${_fmtContextNumber(d.used_tokens)} / ${_fmtContextNumber(d.context_length)}`],
      ['Usage', `${pct}%`],
      ['Window model', modelShort],
      ['Messages', `${Number(d.messages || 0).toLocaleString()}`],
    ];
	    rows.forEach(([label, value]) => {
	      const row = document.createElement('div');
	      row.className = 'chat-context-popup-row';
      const a = document.createElement('span');
      a.textContent = label;
      const b = document.createElement('span');
      b.textContent = value;
      row.appendChild(a);
      row.appendChild(b);
	      popup.appendChild(row);
	    });

	    const memoryOn = d.memory_extraction_enabled !== false;
	    const memoryRow = document.createElement('div');
	    memoryRow.className = 'chat-context-toggle-row';
	    const memoryCopy = document.createElement('div');
	    memoryCopy.className = 'chat-context-toggle-copy';
	    const memoryLabel = document.createElement('span');
	    memoryLabel.textContent = 'Memory extraction';
	    const memoryState = document.createElement('span');
	    memoryState.className = 'chat-context-toggle-state';
	    memoryState.textContent = memoryOn ? 'On' : 'Off';
	    memoryCopy.appendChild(memoryLabel);
	    memoryCopy.appendChild(memoryState);
	    const memoryToggle = document.createElement('button');
	    memoryToggle.type = 'button';
	    memoryToggle.className = `chat-context-toggle${memoryOn ? ' active' : ''}`;
	    memoryToggle.setAttribute('role', 'switch');
	    memoryToggle.setAttribute('aria-label', 'Memory extraction for this chat');
	    memoryToggle.setAttribute('aria-checked', memoryOn ? 'true' : 'false');
	    memoryToggle.addEventListener('click', async (e) => {
	      e.preventDefault();
	      e.stopPropagation();
	      await _setChatMemoryExtraction(!memoryToggle.classList.contains('active'), memoryToggle, memoryState);
	    });
	    memoryRow.appendChild(memoryCopy);
    memoryRow.appendChild(memoryToggle);
    popup.appendChild(memoryRow);

    const memoryInjectionOn = d.memory_injection_enabled !== false;
    const memoryInjectionRow = document.createElement('div');
    memoryInjectionRow.className = 'chat-context-toggle-row';
    const memoryInjectionCopy = document.createElement('div');
    memoryInjectionCopy.className = 'chat-context-toggle-copy';
    const memoryInjectionLabel = document.createElement('span');
    memoryInjectionLabel.textContent = 'Memory injection';
    const memoryInjectionState = document.createElement('span');
    memoryInjectionState.className = 'chat-context-toggle-state';
    memoryInjectionState.textContent = memoryInjectionOn ? 'On' : 'Off';
    memoryInjectionCopy.appendChild(memoryInjectionLabel);
    memoryInjectionCopy.appendChild(memoryInjectionState);
    const memoryInjectionToggle = document.createElement('button');
    memoryInjectionToggle.type = 'button';
    memoryInjectionToggle.className = `chat-context-toggle${memoryInjectionOn ? ' active' : ''}`;
    memoryInjectionToggle.setAttribute('role', 'switch');
    memoryInjectionToggle.setAttribute('aria-label', 'Memory injection for this chat');
    memoryInjectionToggle.setAttribute('aria-checked', memoryInjectionOn ? 'true' : 'false');
    memoryInjectionToggle.addEventListener('click', async (e) => {
      e.preventDefault();
      e.stopPropagation();
      await _setChatMemoryInjection(!memoryInjectionToggle.classList.contains('active'), memoryInjectionToggle, memoryInjectionState);
    });
    memoryInjectionRow.appendChild(memoryInjectionCopy);
    memoryInjectionRow.appendChild(memoryInjectionToggle);
    popup.appendChild(memoryInjectionRow);

    const skillsOn = d.skill_injection_enabled !== false;
    const skillsRow = document.createElement('div');
    skillsRow.className = 'chat-context-toggle-row';
    const skillsCopy = document.createElement('div');
    skillsCopy.className = 'chat-context-toggle-copy';
    const skillsLabel = document.createElement('span');
    skillsLabel.textContent = 'Skill injection';
    const skillsState = document.createElement('span');
    skillsState.className = 'chat-context-toggle-state';
    skillsState.textContent = skillsOn ? 'On' : 'Off';
    skillsCopy.appendChild(skillsLabel);
    skillsCopy.appendChild(skillsState);
    const skillsToggle = document.createElement('button');
    skillsToggle.type = 'button';
    skillsToggle.className = `chat-context-toggle${skillsOn ? ' active' : ''}`;
    skillsToggle.setAttribute('role', 'switch');
    skillsToggle.setAttribute('aria-label', 'Skill injection for this chat');
    skillsToggle.setAttribute('aria-checked', skillsOn ? 'true' : 'false');
    skillsToggle.addEventListener('click', async (e) => {
      e.preventDefault();
      e.stopPropagation();
      await _setChatSkillInjection(!skillsToggle.classList.contains('active'), skillsToggle, skillsState);
    });
    skillsRow.appendChild(skillsCopy);
    skillsRow.appendChild(skillsToggle);
    popup.appendChild(skillsRow);

    if (d.thinking_supported) {
    const thinkingOn = d.thinking_mode === 'on';
    const thinkingRow = document.createElement('div');
    thinkingRow.className = 'chat-context-toggle-row';
    thinkingRow.innerHTML = `<div class="chat-context-toggle-copy"><span>Thinking</span><span class="chat-context-toggle-state">${thinkingOn ? 'On' : 'Off'}</span></div>`;
    const thinkingToggle = document.createElement('button');
    thinkingToggle.type = 'button';
    thinkingToggle.className = `chat-context-toggle${thinkingOn ? ' active' : ''}`;
    thinkingToggle.setAttribute('role', 'switch');
    thinkingToggle.setAttribute('aria-label', 'Thinking for this chat');
    thinkingToggle.setAttribute('aria-checked', thinkingOn ? 'true' : 'false');
    thinkingToggle.addEventListener('click', async (event) => {
      event.stopPropagation();
      thinkingToggle.disabled = true;
      const next = !thinkingToggle.classList.contains('active');
      if (await _saveChatGenerationSettings({ thinking_mode: next ? 'on' : 'off' })) {
        thinkingToggle.classList.toggle('active', next);
        thinkingToggle.setAttribute('aria-checked', next ? 'true' : 'false');
        thinkingRow.querySelector('.chat-context-toggle-state').textContent = next ? 'On' : 'Off';
        uiModule.showToast(`Thinking ${next ? 'on' : 'off'} for this chat`);
      }
      thinkingToggle.disabled = false;
    });
    thinkingRow.appendChild(thinkingToggle);
    popup.appendChild(thinkingRow);
    }

    const effort = document.getElementById('reasoning-effort-wrap');
    if (effort) popup.appendChild(effort);

    const addGenerationSlider = (label, value, min, max, step, formatter, key) => {
      const row = document.createElement('div');
      row.className = 'chat-context-threshold-row';
      row.innerHTML = `<div class="chat-context-threshold-top"><span>${label}</span><span>${formatter(value)}</span></div>`;
      const input = document.createElement('input');
      Object.assign(input, { type: 'range', min: String(min), max: String(max), step: String(step), value: String(value), className: 'chat-context-threshold-slider preset-range' });
      input.addEventListener('input', () => { row.querySelector('.chat-context-threshold-top span:last-child').textContent = formatter(Number(input.value)); });
      input.addEventListener('change', () => _saveChatGenerationSettings({ [key]: key === 'max_tokens_override' && Number(input.value) > 8192 ? null : Number(input.value) }));
      row.appendChild(input); popup.appendChild(row);
    };
    addGenerationSlider('Temperature', effectiveTemperature(d), 0, 2, 0.1, v => Number(v).toFixed(1), 'temperature_override');
    if (temperatureHint(d)) {
      const hintEl = document.createElement('div');
      hintEl.style.cssText = 'font-size:11px;opacity:0.65;margin-top:2px;';
      hintEl.textContent = temperatureHint(d);
      popup.appendChild(hintEl);
    }
    addGenerationSlider('Max tokens', d.max_tokens_override ?? 8448, 256, 8448, 256, v => Number(v) > 8192 ? 'No limit' : Number(v).toLocaleString(), 'max_tokens_override');

	    const threshold = _clampAutoCompactThreshold(d.auto_compact_threshold || 85);
    const thresholdRow = document.createElement('div');
    thresholdRow.className = 'chat-context-threshold-row';
    const thresholdTop = document.createElement('div');
    thresholdTop.className = 'chat-context-threshold-top';
    const thresholdLabel = document.createElement('span');
    thresholdLabel.textContent = 'Auto compact';
    const thresholdValue = document.createElement('span');
    thresholdValue.textContent = `${threshold}%`;
    thresholdTop.appendChild(thresholdLabel);
    thresholdTop.appendChild(thresholdValue);
    const thresholdSlider = document.createElement('input');
    thresholdSlider.type = 'range';
    thresholdSlider.min = '50';
    thresholdSlider.max = '95';
    thresholdSlider.step = '5';
    thresholdSlider.value = String(threshold);
    thresholdSlider.className = 'chat-context-threshold-slider preset-range';
    thresholdSlider.addEventListener('input', () => {
      thresholdValue.textContent = `${_clampAutoCompactThreshold(thresholdSlider.value)}%`;
    });
    thresholdSlider.addEventListener('change', async () => {
      const next = _clampAutoCompactThreshold(thresholdSlider.value);
      thresholdSlider.disabled = true;
      try {
        let res;
        try {
          res = await fetch('/api/auth/settings', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            credentials: 'same-origin',
            body: JSON.stringify({ auto_compact_threshold_percent: next }),
          });
        } finally {
          invalidateSettings();
        }
        if (!res.ok) throw new Error(await res.text());
        _contextHeaderData = { ..._contextHeaderData, auto_compact_threshold: next };
        uiModule.showToast(`Auto compact at ${next}%`);
        await refreshChatContextHeader('threshold');
      } catch (err) {
        uiModule.showError(`Could not save auto compact threshold: ${err.message || err}`);
        thresholdSlider.value = String(threshold);
        thresholdValue.textContent = `${threshold}%`;
      } finally {
        thresholdSlider.disabled = false;
      }
    });
    thresholdRow.appendChild(thresholdTop);
    thresholdRow.appendChild(thresholdSlider);
    popup.appendChild(thresholdRow);

    if (d.can_compact) {
      const compactBtn = document.createElement('button');
      compactBtn.type = 'button';
      compactBtn.className = 'chat-context-compact-btn';
      compactBtn.innerHTML = '<svg width="13" height="13" viewBox="0 0 14 14" aria-hidden="true" style="position:relative;left:-2px"><circle cx="7" cy="7" r="5.5" fill="none" stroke="currentColor" stroke-width="1.5" opacity="0.35"></circle><circle cx="7" cy="7" r="5.5" fill="none" stroke="currentColor" stroke-width="1.5" stroke-dasharray="20 35" stroke-linecap="round" transform="rotate(-90 7 7)"></circle></svg><span>Compact</span>';
      compactBtn.addEventListener('click', async (e) => {
        e.stopPropagation();
        compactBtn.disabled = true;
        compactBtn.replaceChildren();
        try {
          const wp = spinnerModule.createWhirlpool(13);
          wp.element.style.margin = '0 5px 0 0';
          wp.element.style.transform = 'translateY(-2px)';
          compactBtn.appendChild(wp.element);
        } catch (_) {}
        compactBtn.appendChild(document.createTextNode('Compacting'));
        const ok = await compactCurrentChatContext();
        if (!ok) {
          compactBtn.disabled = false;
          compactBtn.textContent = 'Compact failed';
        }
      });
      popup.appendChild(compactBtn);
    }

    pill.classList.add('open');
    _contextHeaderAnchorEl?.classList?.add('open');
    _positionContextHeaderPopup(popup, _contextHeaderAnchorEl);
    setTimeout(() => {
      if (!popup.isConnected) return;
      const closeOnEscape = (ev) => {
        if (ev.key !== 'Escape') return;
        ev.preventDefault();
        ev.stopPropagation();
        _closeContextHeaderPopup();
      };
      document.addEventListener('keydown', closeOnEscape, true);
      const close = (ev) => {
        if (popup.contains(ev.target) || pill.contains(ev.target) || _contextHeaderAnchorEl?.contains?.(ev.target)) return;
        _closeContextHeaderPopup();
      };
      document.addEventListener('pointerdown', close, true);
      _contextHeaderPopupCleanup = () => {
        document.removeEventListener('pointerdown', close, true);
        document.removeEventListener('keydown', closeOnEscape, true);
      };
    }, 0);
  }

	  function _bindContextHeaderPill() {
	    if (_contextHeaderBound) return;
	    _contextHeaderBound = true;
    const pill = document.getElementById('chat-context-pill');
    if (!pill) return;
    pill.addEventListener('click', (e) => {
      e.preventDefault();
      e.stopPropagation();
      _showContextHeaderPopup(pill);
    });
	  }

	  async function _setChatMemoryExtraction(enabled, toggleBtn, stateText) {
	    const sid = await _resolveCurrentSessionId({ adopt: true });
	    if (!sid) {
	      uiModule.showToast('Open a chat first');
	      return false;
	    }
	    const next = !!enabled;
	    if (toggleBtn) toggleBtn.disabled = true;
	    try {
	      const res = await fetch(`/api/session/${encodeURIComponent(sid)}/memory-extraction`, {
	        method: 'POST',
	        headers: { 'Content-Type': 'application/json' },
	        credentials: 'same-origin',
	        body: JSON.stringify({ enabled: next }),
	      });
	      if (!res.ok) throw new Error(await res.text());
	      _contextHeaderData = {
	        ...(_contextHeaderData || {}),
	        memory_extraction_enabled: next,
	      };
	      if (toggleBtn) {
	        toggleBtn.classList.toggle('active', next);
	        toggleBtn.setAttribute('aria-checked', next ? 'true' : 'false');
      }
      if (stateText) stateText.textContent = next ? 'On' : 'Off';
      uiModule.showToast(next ? 'Memory extraction on for this chat' : 'Memory extraction off for this chat');
      // The popup already contains the updated state. Refreshing the whole
      // context header here removes and recreates the popup while the user is
      // interacting with it, which makes the dropdown appear to close.
      return true;
	    } catch (err) {
	      uiModule.showError(`Could not save memory extraction: ${err.message || err}`);
	      return false;
	    } finally {
	      if (toggleBtn) toggleBtn.disabled = false;
	    }
	  }

  async function _setChatSkillInjection(enabled, toggleBtn, stateText) {
	    const sid = await _resolveCurrentSessionId({ adopt: true });
	    if (!sid) {
	      uiModule.showToast('Open a chat first');
	      return false;
	    }
	    const next = !!enabled;
	    if (toggleBtn) toggleBtn.disabled = true;
	    try {
	      const res = await fetch(`/api/session/${encodeURIComponent(sid)}/skill-injection`, {
	        method: 'POST',
	        headers: { 'Content-Type': 'application/json' },
	        credentials: 'same-origin',
	        body: JSON.stringify({ enabled: next }),
	      });
	      if (!res.ok) throw new Error(await res.text());

	      _contextHeaderData = {
	        ...(_contextHeaderData || {}),
	        skill_injection_enabled: next,
	      };
      if (toggleBtn) {
	        toggleBtn.classList.toggle('active', next);
	        toggleBtn.setAttribute('aria-checked', next ? 'true' : 'false');
      }
      if (stateText) stateText.textContent = next ? 'On' : 'Off';
      uiModule.showToast(next ? 'Skill injection on for this chat' : 'Skill injection off for this chat');
      return true;
    } catch (err) {
      uiModule.showError(`Could not save skill injection: ${err.message || err}`);
      return false;
    } finally {
      if (toggleBtn) toggleBtn.disabled = false;
    }
  }

  async function _setChatMemoryInjection(enabled, toggleBtn, stateText) {
    const sid = await _resolveCurrentSessionId({ adopt: true });
    if (!sid) {
      uiModule.showToast('Open a chat first');
      return false;
    }
    const next = !!enabled;
    if (toggleBtn) toggleBtn.disabled = true;
    try {
      const res = await fetch(`/api/session/${encodeURIComponent(sid)}/memory-injection`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'same-origin',
        body: JSON.stringify({ enabled: next }),
      });
      if (!res.ok) throw new Error(await res.text());
      _contextHeaderData = {
        ...(_contextHeaderData || {}),
        memory_injection_enabled: next,
      };
      if (toggleBtn) {
        toggleBtn.classList.toggle('active', next);
        toggleBtn.setAttribute('aria-checked', next ? 'true' : 'false');
      }
      if (stateText) stateText.textContent = next ? 'On' : 'Off';
      uiModule.showToast(next ? 'Memory injection on for this chat' : 'Memory injection off for this chat');
      return true;
    } catch (err) {
      uiModule.showError(`Could not save memory injection: ${err.message || err}`);
      return false;
    } finally {
      if (toggleBtn) toggleBtn.disabled = false;
    }
  }

  async function _saveChatGenerationSettings(change) {
    const sid = await _resolveCurrentSessionId({ adopt: true });
    if (!sid) return false;
    const next = { thinking_mode: _contextHeaderData?.thinking_mode || '', temperature_override: _contextHeaderData?.temperature_override ?? null, max_tokens_override: _contextHeaderData?.max_tokens_override ?? null, ...change };
    try {
      const res = await fetch(`/api/session/${encodeURIComponent(sid)}/generation-settings`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, credentials: 'same-origin', body: JSON.stringify(next) });
      if (!res.ok) throw new Error(await res.text());
      _contextHeaderData = { ..._contextHeaderData, ...await res.json() };
      const session = _liveSessionModule()?.getSessions?.().find(item => item.id === sid);
      if (session) Object.assign(session, {
        thinking_mode: _contextHeaderData.thinking_mode,
        temperature_override: _contextHeaderData.temperature_override,
        max_tokens_override: _contextHeaderData.max_tokens_override,
      });
      return true;
    } catch (err) { uiModule.showError(`Could not save chat settings: ${err.message || err}`); return false; }
  }

	  export async function compactCurrentChatContext() {
    const sm = _liveSessionModule();
    const sid = await _resolveCurrentSessionId({ adopt: true });
    if (!sid) {
      uiModule.showToast('Open a chat first');
      return false;
    }
    try {
      const res = await fetch(`/api/session/${encodeURIComponent(sid)}/compact`, { method: 'POST' });
      if (!res.ok) throw new Error(await res.text());
      uiModule.showToast('Context compacted');
      _closeContextHeaderPopup();
      if (sm && sm.selectSession) await sm.selectSession(sid, { keepSidebar: true, showLoading: false });
      refreshChatContextHeader('compact');
      return true;
    } catch (err) {
      uiModule.showError(`Compact failed: ${err.message || err}`);
      return false;
    }
  }
  try { window.compactCurrentChatContext = compactCurrentChatContext; } catch (_) {}

  export async function refreshChatContextHeader(reason = '') {
    _bindContextHeaderPill();
    const pill = document.getElementById('chat-context-pill');
    if (!pill) return;
    const sm = _liveSessionModule();
    const sid = await _resolveCurrentSessionId({ adopt: false });
    const seq = ++_contextHeaderSeq;
    if (!sid) {
      _contextHeaderData = null;
      pill.hidden = true;
      _closeContextHeaderPopup();
      return;
    }
    pill.hidden = false;
    pill.classList.add('loading');
    try {
      const res = await fetch(`/api/session/${encodeURIComponent(sid)}/context`, { credentials: 'same-origin' });
      if (!res.ok) throw new Error(await res.text());
      const data = await res.json();
      if (seq !== _contextHeaderSeq) return;
      const latestSm = _liveSessionModule();
      if (!latestSm.getCurrentSessionId || latestSm.getCurrentSessionId() !== sid) return;
      _contextHeaderData = data;
      const pct = Number(data.context_percent || 0);
      _renderContextHeaderRing(pill, pct);
      pill.title = 'Chat settings';
      pill.classList.remove('warn', 'danger');
      const colorClass = _contextColorClass(pct);
      if (colorClass) pill.classList.add(colorClass);
      pill.classList.remove('loading');
      if (pill.classList.contains('open')) {
        const anchor = _contextHeaderAnchorEl;
        _closeContextHeaderPopup();
        _showContextHeaderPopup(anchor);
      }
    } catch (err) {
      if (seq !== _contextHeaderSeq) return;
      _contextHeaderData = null;
      pill.hidden = true;
      pill.classList.remove('loading', 'warn', 'danger');
      _closeContextHeaderPopup();
      console.warn('context header refresh failed:', reason, err);
    }
  }
  try { window.refreshChatContextHeader = refreshChatContextHeader; } catch (_) {}

  function _setForegroundChatBusy(active) {
    try {
      window.__odysseusChatBusy = !!active;
      window.__odysseusChatBusyUntil = active ? Date.now() + 120000 : Date.now() + 1200;
      window.dispatchEvent(new CustomEvent('odysseus:chat-busy-change', { detail: { active: !!active } }));
    } catch (_) {}
  }
  let _pendingContinue = null; // Stores the stopped AI element to merge with new response
  function _createChatSendPerf() {
    const started = (performance && performance.now) ? performance.now() : Date.now();
    let last = started;
    let reported = false;
    const stages = [];
    const now = () => (performance && performance.now) ? performance.now() : Date.now();
    return {
      mark(name) {
        const t = now();
        stages.push({ name, delta_ms: Math.round(t - last), at_ms: Math.round(t - started) });
        last = t;
      },
      report(extra) {
        if (reported) return;
        const total = Math.round(now() - started);
        const slowStage = stages.some(s => (s.delta_ms || 0) >= 1500);
        if (total < 1500 && !slowStage) return;
        reported = true;
        const payload = JSON.stringify({
          type: 'chat_send',
          total_ms: total,
          stages,
          extra: extra || '',
          session: sessionModule && sessionModule.getCurrentSessionId ? sessionModule.getCurrentSessionId() : '',
        });
        try {
          if (navigator.sendBeacon) {
            navigator.sendBeacon(`${API_BASE}/api/client-perf`, new Blob([payload], { type: 'application/json' }));
            return;
          }
        } catch (_) {}
        try {
          fetch(`${API_BASE}/api/client-perf`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: payload,
            keepalive: true,
            credentials: 'same-origin',
          }).catch(() => {});
        } catch (_) {}
      }
    };
  }

  function _hashSessionCandidate() {
    try {
      const hashId = String(window.location.hash || '').replace(/^#/, '').trim();
      if (!hashId) return '';
      if (/^(document|note|image|email|event|task|skill|research)-/.test(hashId) || /^open=notes&note=/.test(hashId)) return '';
      if (!/^[A-Za-z0-9_-]{1,128}$/.test(hashId)) return '';
      return encodeURIComponent(hashId);
    } catch (_) {
      return '';
    }
  }

  async function _adoptOpenedSessionBeforeAutoCreate() {
    if (!sessionModule || !sessionModule.getCurrentSessionId || sessionModule.getCurrentSessionId()) return true;
    // Don't adopt a stale session when the user explicitly started a New Chat
    // (pending state set) — the send path must materialize the pending session.
    if (sessionModule.hasPendingChat && sessionModule.hasPendingChat()) return false;
    const activeRowId = document.querySelector('.list-item.active-session[data-session-id], .session-item.active[data-session-id]')?.dataset?.sessionId || '';
    const hashId = _hashSessionCandidate();
    const lastSelectedId = String(window.__odysseusLastSelectedSessionId || '').trim();
    const targetId = activeRowId || hashId || lastSelectedId;
    if (!targetId) return false;
    try {
      window.__odysseusComposerUserEdited = true;
      if (sessionModule.selectSession) {
        await sessionModule.selectSession(targetId, { keepSidebar: true, showLoading: false });
      } else if (sessionModule.setCurrentSessionId) {
        sessionModule.setCurrentSessionId(targetId);
      }
      return !!(sessionModule.getCurrentSessionId && sessionModule.getCurrentSessionId());
    } catch (_) {
      return false;
    }
  }

  // ── Auto-recovery: when a turn's stream silently dies (connection drop) or
  // goes quiet while the connection is alive, re-engage the model with a
  // completion handshake instead of leaving it hung. Capped so it can't loop.
  let _autoNudges = 0;             // handshakes fired for the CURRENT user turn
  let _autoContinuePending = false; // marks the next submit as an auto-continue (don't reset the counter)
  const _AUTO_NUDGE_CAP = 3;

  // shortModel and modelColor are now in chatRenderer.js
  var _shortModel = chatRenderer.shortModel;
  var _modelRouteLabel = chatRenderer.modelRouteLabel;
  var _sameModelName = chatRenderer.sameModelName;
  var _applyModelColor = chatRenderer.applyModelColor;
  function _setRoleModelLabel(roleEl, requestedModel, actualModel, opts) {
    if (!roleEl) return;
    opts = opts || {};
    const tsSpan = roleEl.querySelector('.role-timestamp');
    const req = requestedModel || actualModel || '';
    const actual = actualModel || requestedModel || '';
    let label = _modelRouteLabel(
      req,
      actual,
      opts.requestedEndpointLabel,
      opts.actualEndpointLabel,
      opts.requestedEndpointId,
      opts.actualEndpointId,
    );
    if (opts.suffix) label += ' (' + opts.suffix + ')';
    if (opts.characterName) label = opts.characterName;
    roleEl.textContent = label + ' ';
    _applyModelColor(roleEl, actual || req);
    const endpointChanged = Boolean(
      opts.requestedEndpointId
      && opts.actualEndpointId
      && opts.requestedEndpointId !== opts.actualEndpointId
    );
    if (req && actual && (!_sameModelName(req, actual) || endpointChanged)) {
      roleEl.title = req + ' -> ' + actual
        + (endpointChanged ? ' (' + opts.requestedEndpointLabel + ' -> ' + opts.actualEndpointLabel + ')' : '')
        + (opts.reason ? ': ' + opts.reason : '');
    } else if (!opts.reason) {
      roleEl.removeAttribute('title');
    }
    if (tsSpan) roleEl.appendChild(tsSpan);
  }

  function _bestKnownStreamModel(routeSnapshot) {
    try {
      const current = sessionModule.getCurrentModel ? sessionModule.getCurrentModel() : '';
      if (current) return current;
    } catch (_) {}
    try {
      const pending = sessionModule.getPendingChat && sessionModule.getPendingChat();
      if (pending && pending.modelId) return pending.modelId;
    } catch (_) {}
    try {
      const lastPicked = window.__odysseusLastPickedRoute || null;
      if (lastPicked && lastPicked.model && Date.now() - (lastPicked.picked_at || 0) < 10 * 60 * 1000) {
        return lastPicked.model;
      }
    } catch (_) {}
    if (routeSnapshot && routeSnapshot.model) return routeSnapshot.model;
    try {
      const dc = window.__odysseusDefaultChat || JSON.parse(localStorage.getItem('odysseus-default-chat-cache') || 'null');
      if (dc && dc.model) return dc.model;
    } catch (_) {}
    return '';
  }
  // Per-session research tracking (supports concurrent research across sessions)
  const _researchingStreamIds = new Set();
  let _researchTimerEl = null, _researchTimerInterval = null;
  let _researchStartTime = 0, _researchAvgDuration = null;
  let _researchSynapse = null;
  function _clearResearchTimer() {
    if (_researchTimerInterval) { clearInterval(_researchTimerInterval); _researchTimerInterval = null; }
    if (_researchTimerEl) { _researchTimerEl.remove(); _researchTimerEl = null; }
    if (_researchSynapse) {
      // Mark complete first so the user briefly sees the "done" state,
      // then tear it down on next tick.
      try { _researchSynapse.complete(); } catch {}
      const s = _researchSynapse;
      _researchSynapse = null;
      setTimeout(() => { try { s.destroy(); } catch {} }, 800);
    }
    _researchStartTime = 0;
    _researchAvgDuration = null;
  }

  /** Append a "Generate Visual Report" button — delegates to chatRenderer. */
  function _appendViewReportLink(msgEl, sessionId) {
    const body = msgEl.querySelector('.body');
    if (body) chatRenderer.appendReportButton(body, sessionId);
  }

  function _stripDocumentFenceForChat(text, { final = false } = {}) {
    let s = String(text || '').replace(/<?\|end\|>?/g, '');
    const markerMatch = /```(?:create_document|documen(?:t)?)\s*\n/i.exec(s);
    if (!markerMatch) return s;
    const before = s.slice(0, markerMatch.index).trimEnd();
    const fenceStart = markerMatch.index;
    const openingEnd = s.indexOf('\n', fenceStart);
    const closeIdx = openingEnd >= 0 ? s.indexOf('\n```', openingEnd + 1) : -1;
    const after = closeIdx >= 0 ? s.slice(closeIdx + 4).trimStart() : '';
    const visible = [before, after].filter(Boolean).join('\n\n').trim();
    return final && !visible ? 'Done.' : visible;
  }

  function _stripIncompleteRawToolJsonForChat(text) {
    const s = String(text || '');
    const starts = ['[{"function"', '[\n{"function"', '{"function"'];
    let idx = -1;
    for (const marker of starts) idx = Math.max(idx, s.lastIndexOf(marker));
    if (idx < 0) return s;
    const tail = s.slice(idx);
    // Complete raw OpenAI-style function blobs are removed by stripToolBlocks.
    // While the stream is still mid-JSON, hide the tail so it never flashes in
    // the chat bubble as prose.
    if (!/"type"\s*:\s*"function"/.test(tail) || !/\}\s*\]?\s*(?:<\/?\|(?:assistant|assistan|user|system|tool)\|>?)?\s*$/i.test(tail)) {
      return s.slice(0, idx);
    }
    return s;
  }

  function _streamDisplayText(text, opts = {}) {
    return stripToolBlocks(_stripIncompleteRawToolJsonForChat(_stripDocumentFenceForChat(text, opts)));
  }

  function _showDocumentWritingStatus(contentEl) {
    const msg = contentEl && contentEl.closest ? contentEl.closest('.msg') : null;
    const chatBox = document.getElementById('chat-history');
    if (!msg || !chatBox) {
      if (contentEl) contentEl.textContent = 'Writing...';
      return;
    }
    let thread = msg._docWritingThread;
    if (!thread || !thread.isConnected) {
      thread = document.createElement('div');
      thread.className = 'agent-thread streaming has-bottom';
      thread.dataset.docWriting = '1';
      const prev = msg.previousElementSibling;
      if (prev && (prev.classList.contains('msg') || prev.classList.contains('agent-thread'))) {
        thread.classList.add('has-top');
      }
      const node = document.createElement('div');
      node.className = 'agent-thread-node running';
      node.innerHTML = '<div class="agent-thread-dot"></div><div class="agent-thread-header"><span class="agent-thread-icon">▶</span><span class="agent-thread-tool">Writing</span><span class="agent-thread-wave">▁▂▃</span></div><div class="agent-thread-content"></div>';
      thread.appendChild(node);
      chatBox.insertBefore(thread, msg);
      msg._docWritingThread = thread;

      const waveEl = node.querySelector('.agent-thread-wave');
      if (waveEl) {
        const waveFrames = ['▁▂▃', '▂▃▄', '▃▄▅', '▄▅▆', '▅▆▇', '▆▅▄', '▅▄▃', '▄▃▂'];
        let waveIdx = 0;
        node._waveInterval = setInterval(() => {
          waveIdx = (waveIdx + 1) % waveFrames.length;
          waveEl.textContent = waveFrames[waveIdx];
        }, 100);
      }
      node._startTime = Date.now();
      node._elapsedTicker = setInterval(() => {
        const hdr = node.querySelector('.agent-thread-header');
        if (!hdr) return;
        let el = hdr.querySelector('.agent-thread-elapsed');
        if (!el) {
          el = document.createElement('span');
          el.className = 'agent-thread-elapsed';
          const icon = hdr.querySelector('.agent-thread-icon');
          if (icon && icon.nextSibling) hdr.insertBefore(el, icon.nextSibling);
          else hdr.appendChild(el);
        }
        const s = (Date.now() - node._startTime) / 1000;
        el.textContent = s < 60 ? `${s.toFixed(2)}s` : `${Math.floor(s / 60)}m ${(s % 60).toFixed(2).padStart(5, '0')}s`;
      }, 50);
    }
    msg.style.display = 'none';
  }

  function _finishDocumentWritingStatus(msg, ok = true) {
    const thread = msg && msg._docWritingThread;
    if (!thread || !thread.isConnected) return;
    thread.classList.remove('streaming');
    const node = thread.querySelector('.agent-thread-node');
    if (!node) return;
    if (node._waveInterval) { clearInterval(node._waveInterval); node._waveInterval = null; }
    if (node._elapsedTicker) { clearInterval(node._elapsedTicker); node._elapsedTicker = null; }
    node.classList.remove('running');
    if (!ok) node.classList.add('error');
    const icon = node.querySelector('.agent-thread-icon');
    if (icon) icon.textContent = ok ? '✓' : '✗';
    const wave = node.querySelector('.agent-thread-wave');
    if (wave) wave.remove();
    if (!node.querySelector('.agent-thread-status')) {
      const status = document.createElement('span');
      status.className = 'agent-thread-status';
      status.textContent = ok ? 'done' : 'failed';
      const header = node.querySelector('.agent-thread-header');
      if (header) header.appendChild(status);
    }
  }

  let currentAccumulated = ''; // Track accumulated text across function scope
  let currentHolder = null; // Track current message holder
  let currentSpinner = null; // Track current spinner for stop cleanup

  // Background streaming support
  const _backgroundStreams = new Map(); // sessionId -> { status, accumulated, sourcesHtml, abortCtrl, query, metrics }
  const _activeStreams = new Map();     // sessionId -> { abortCtrl, holder, query, startedAt, cancelViewWork, finalizeView }
  const _resumingStreams = new Set();   // sessionId -> a resumeStream() reader is live (re-attach lock)
  const _terminalSavedStreams = new Set(); // sessionId -> canonical terminal event seen by active reader
  const _streamRunIds = new Map();      // sessionId -> opaque identity of the current send's detached run
  const _streamGenerations = new Map(); // sessionId -> generation of the current (latest) send
  const _sendStates = new Map();        // sessionId -> { generation, abortCtrl } of the current send, installed synchronously at send commit so Stop never has to borrow an older send's controller
  const _pendingRunStops = new Map();   // 'sessionId:generation' -> abortCtrl|null; Stop queued for that send while it awaits headers. Keyed per send so concurrent sends' cancellation intents never displace each other.
  let _streamSessionId = null; // Session ID for the currently active reader loop
  let _lastReaderActivity = 0; // Timestamp of last reader.read() success — used to detect frozen streams
  let _webLockRelease = null;  // Function to release the Web Lock held during streaming
  let _staleStreamProbeInFlight = false;
  const STALE_LOCAL_STREAM_MS = 15000;

  /** Check if an SSE reader is still actively connected for a session. */
  function hasActiveStream(sessionId) {
    return _activeStreams.has(sessionId) || _streamSessionId === sessionId ||
           _resumingStreams.has(sessionId);
  }

  function _getForegroundStreamState() {
    try {
      const sid = sessionModule && sessionModule.getCurrentSessionId && sessionModule.getCurrentSessionId();
      return sid ? (_activeStreams.get(sid) || null) : null;
    } catch (_) {
      return null;
    }
  }

  function _syncForegroundStreamGlobals() {
    const active = _getForegroundStreamState();
    isStreaming = !!active;
    currentAbort = active ? active.abortCtrl : null;
    currentHolder = active ? active.holder : null;
    try {
      const working = !!active || _activeStreams.size > 0 || _backgroundStreams.size > 0 || !!_sendInFlight;
      document.body.classList.toggle('chat-agent-working', working);
      const scrollBtn = document.getElementById('scroll-bottom-btn');
      if (scrollBtn) scrollBtn.classList.toggle('agent-working', working);
      window.dispatchEvent(new CustomEvent('odysseus-agent-working-change', { detail: { working } }));
    } catch (_) {}
    _setForegroundChatBusy(!!active || !!_sendInFlight);
    return active;
  }

  function _touchStreamActivity(sessionId) {
    const now = Date.now();
    _lastReaderActivity = now;
    const active = sessionId ? _activeStreams.get(sessionId) : null;
    if (active) active.lastActivity = now;
    return now;
  }

  /** Stable cost identity for one logical metrics segment within a run. */
  function _metricsCostRecordId(runId, event) {
    if (!runId) return '';
    return `${runId}:${event && event.teacher ? 'teacher' : 'primary'}`;
  }

  /** POST the exact Stop for one observed run identity. */
  function _postExactStop(sessionId, runId) {
    fetch(`/api/chat/stop/${encodeURIComponent(sessionId)}`, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'X-Odysseus-Run-Id': runId },
    }).catch(() => {});
  }

  /** Stop only the exact detached run whose identity this browser observed. */
  function _stopExactRun(sessionId, abortCtrl = null) {
    if (!sessionId) return false;
    const runId = _streamRunIds.get(sessionId);
    if (!runId) {
      // Queue against the CURRENT send's generation: its POST is the only
      // identity channel that can name the run, so the Stop fires from that
      // send's own header arrival even if a replacement starts meanwhile.
      const generation = _streamGenerations.get(sessionId) || 0;
      const pendingKey = sessionId + ':' + generation;
      if (abortCtrl || !_pendingRunStops.has(pendingKey)) {
        _pendingRunStops.set(pendingKey, abortCtrl);
      }
      return false;
    }
    _postExactStop(sessionId, runId);
    return true;
  }

  function _rememberStreamRunId(sessionId, runId, generation) {
    if (!sessionId || !runId) return;
    // A superseded send must not record its run id as the session's current
    // identity, but it must still flush its own queued Stop: this is the only
    // channel that can cancel that run when the replacement dies before its
    // own POST reaches the server.
    if (_streamGenerations.get(sessionId) === generation) {
      _streamRunIds.set(sessionId, runId);
    }
    const pendingKey = sessionId + ':' + generation;
    if (!_pendingRunStops.has(pendingKey)) return;
    const pendingAbort = _pendingRunStops.get(pendingKey);
    _pendingRunStops.delete(pendingKey);
    _postExactStop(sessionId, runId);
    if (pendingAbort && !pendingAbort.signal.aborted) {
      pendingAbort._reason = 'user-stop';
      pendingAbort.abort();
    }
  }

  // Sources box builder and toggleSources are now in chatRenderer.js
  var _buildSourcesBox = chatRenderer.buildSourcesBox;

  // Browser notifications now in chatStream.js
  var _notifyResearchComplete = chatStream.notifyResearchComplete;

  // Model/image pricing, _buildImageBubble now in chatRenderer.js
  var _buildImageBubble = chatRenderer.buildImageBubble;
  var getModelCost = chatRenderer.getModelCost;
  var getImageCost = chatRenderer.getImageCost;

  function _appendGeneratedImageBubble(data, sessionId = null) {
    const imageUrl = data?.image_url || data?.url || '';
    if (!imageUrl) return false;
    const targetSessionId = sessionId || data?.session_id || data?.sessionId || '';
    if (
      targetSessionId
      && sessionModule?.getCurrentSessionId
      && sessionModule.getCurrentSessionId() !== targetSessionId
    ) {
      return false;
    }
    const chatBox = document.getElementById('chat-history');
    if (!chatBox) return false;
    const imageKey = String(data.image_id || imageUrl);
    const exists = Array.from(chatBox.querySelectorAll('.generated-image-wrap')).some(el => (
      el.dataset.imageKey === imageKey ||
      el.dataset.imageUrl === imageUrl ||
      el.querySelector('img.generated-image')?.getAttribute('src') === imageUrl
    ));
    if (exists) return false;
    const bubble = _buildImageBubble(
      imageUrl,
      data.image_prompt,
      data.image_model,
      data.image_size,
      data.image_quality,
      data.image_id
    );
    bubble.dataset.imageKey = imageKey;
    bubble.dataset.imageUrl = imageUrl;
    chatBox.appendChild(bubble);
    uiModule.scrollHistory();
    window.dispatchEvent(new CustomEvent('gallery-refresh'));
    return true;
  }

  // stripToolBlocks and roleTimestamp now in chatRenderer.js
  var stripToolBlocks = chatRenderer.stripToolBlocks;

  function _normalizeEndpointForCompare(url) {
    if (!url) return '';
    try {
      const u = new URL(String(url), window.location.origin);
      let path = u.pathname.replace(/\/+$/, '');
      const suffixes = [
        '/v1/chat/completions', '/chat/completions',
        '/v1/completions', '/completions',
        '/v1/messages', '/messages',
        '/v1/models', '/models',
      ];
      for (const suffix of suffixes) {
        if (path.toLowerCase().endsWith(suffix)) {
          path = path.slice(0, -suffix.length).replace(/\/+$/, '');
          break;
        }
      }
      return (u.origin + path).toLowerCase();
    } catch (_) {
      return String(url).trim().replace(/\/+$/, '').toLowerCase();
    }
  }

  async function _probeCurrentEndpointStatus(endpointUrl, signal) {
    const target = _normalizeEndpointForCompare(endpointUrl);
    if (!target) return null;
    const modelsRes = await fetch(`${API_BASE}/api/models`, { credentials: 'same-origin', signal });
    if (!modelsRes.ok) return null;
    const modelsData = await modelsRes.json().catch(() => ({}));
    const item = (modelsData.items || []).find(ep =>
      _normalizeEndpointForCompare(ep.url || ep.endpoint_url || ep.base_url) === target
    );
    if (!item || !item.endpoint_id) return null;

    const probesRes = await fetch(`${API_BASE}/api/model-endpoints/probe-local`, {
      credentials: 'same-origin',
      signal,
    });
    if (!probesRes.ok) return null;
    const probes = await probesRes.json().catch(() => ({}));
    return probes[item.endpoint_id] || null;
  }

  const SEARCH_MODE_BODY_CLASS = 'search-mode-active';
  const SEARCH_MODE_PLACEHOLDER = 'Search with SearXNG...';

  function _isSearchMode() {
    try { return !!Storage.getToggle('search_mode', false); } catch (_) { return false; }
  }

  function _syncSearchModePlaceholder() {
    if (typeof window._syncComposerPlaceholder === 'function') {
      window._syncComposerPlaceholder();
      return;
    }
    const input = uiModule.el('message');
    if (input) {
      input.setAttribute('placeholder', _isSearchMode() ? SEARCH_MODE_PLACEHOLDER : 'Message Odysseus...');
    }
  }

  function _setSearchMode(active, options = {}) {
    const on = !!active;
    try { Storage.setToggle('search_mode', on); } catch (_) {}
    document.body.classList.toggle(SEARCH_MODE_BODY_CLASS, on);
    _syncSearchModePlaceholder();
    if (!options.silent && uiModule.showToast) {
      uiModule.showToast(on ? 'Search mode on' : 'Search mode off', 1600);
    }
  }

  function _toggleSearchMode() {
    _setSearchMode(!_isSearchMode());
  }

  function _wireComposerSwipeSearch(composer) {
    const bar = composer && composer.closest ? composer.closest('.chat-input-bar') : null;
    if (!bar || bar.dataset.swipeSearchWired === 'true') return false;
    bar.dataset.swipeSearchWired = 'true';
    let startX = 0;
    let startY = 0;
    let startedAt = 0;
    let tracking = false;
    bar.addEventListener('touchstart', (e) => {
      if (e.touches.length !== 1) { tracking = false; return; }
      const target = e.target;
      if (target && target.closest && target.closest('button, a, .model-picker-menu, .overflow-menu')) {
        tracking = false;
        return;
      }
      const touch = e.touches[0];
      startX = touch.clientX;
      startY = touch.clientY;
      startedAt = Date.now();
      tracking = true;
    }, { passive: true });
    bar.addEventListener('touchend', (e) => {
      if (!tracking) return;
      tracking = false;
      const touch = e.changedTouches && e.changedTouches[0];
      if (!touch) return;
      const dx = touch.clientX - startX;
      const dy = touch.clientY - startY;
      if (Date.now() - startedAt > 700) return;
      if (dx < 64 || Math.abs(dy) > 50 || dx < Math.abs(dy) * 1.4) return;
      if (composer.selectionStart !== composer.selectionEnd) return;
      e.preventDefault();
      _toggleSearchMode();
    }, { passive: false });
    bar.addEventListener('keydown', (e) => {
      if (e.target !== composer) return;
      if (e.key !== 'Tab' || e.altKey || e.ctrlKey || e.metaKey || e.shiftKey) return;
      if (!_isSearchMode() && composer.value.trim()) return;
      e.preventDefault();
      _toggleSearchMode();
    });
    return true;
  }

  /**
   * Initialize with dependencies
   */
  export function init(apiBase) {
    API_BASE = apiBase;
    _setSearchMode(_isSearchMode(), { silent: true });
    window.__odysseusSetSearchMode = (active) => _setSearchMode(active, { silent: true });
    window.__odysseusQueueComposerText = (text) => {
      if (!isStreaming && !_sendInFlight) return false;
      return _queueAgentRequest(text);
    };
    initSlashCommands({ apiBase, isStreaming: () => !!_getForegroundStreamState() });
    // Initialize email inbox
    emailInbox.init(documentModule);
    // Wire the slash-command autocomplete popup on the chat composer. The
    // dispatcher already handles the typed command — this just surfaces the
    // registry as a discoverable menu when the user starts a message with /.
    import('./slashAutocomplete.js?v=20261231onename').then(mod => {
      const ta = document.getElementById('message');
      if (ta && mod.initSlashAutocomplete) mod.initSlashAutocomplete(ta);
    }).catch(() => {});

    // ArrowUp on the composer recalls previous user prompts from this chat.
    const _wireArrowUpRecall = (composer) =>
      wireArrowUpRecall(composer, () => getUserMessagesFromChatHistory(), {
        autoResize: uiModule?.autoResize,
      });

    const composer = document.getElementById('message');
    if (!_wireArrowUpRecall(composer)) {
      // Init can run before #message exists (templated UI); short retries only.
      try { requestAnimationFrame(() => _wireArrowUpRecall(document.getElementById('message'))); } catch (_) {}
      setTimeout(() => _wireArrowUpRecall(document.getElementById('message')), 250);
    }
    if (!_wireComposerSwipeSearch(composer)) {
      try { requestAnimationFrame(() => _wireComposerSwipeSearch(document.getElementById('message'))); } catch (_) {}
      setTimeout(() => _wireComposerSwipeSearch(document.getElementById('message')), 250);
    }
  }

  // addMessage, createMsgFooter, displayMetrics, hideWelcomeScreen, showWelcomeScreen
  // are now in chatRenderer.js — referenced via the public API delegation above.
  var addMessage = chatRenderer.addMessage;
  var createMsgFooter = chatRenderer.createMsgFooter;
  var displayMetrics = chatRenderer.displayMetrics;
  var hideWelcomeScreen = chatRenderer.hideWelcomeScreen;
  var showWelcomeScreen = chatRenderer.showWelcomeScreen;

  /**
   * Update submit button state
   */
  function updateSubmitButton(state, submitBtn) {
    if (!submitBtn) return;

    if (state === 'streaming') {
      // Clear any pending transitions from + → arrow swap
      submitBtn.classList.remove('anim-spin', 'anim-spin-swap', 'anim-land', 'mic-mode', 'newchat-mode', 'newchat-expanded', 'recording');
      // Ensure arrow icon is showing before launch
      var icons = window._odysseusBtnIcons;
      if (icons) submitBtn.innerHTML = icons.send;
      void submitBtn.offsetWidth;
      // Arrow launches up, then stop icon lands in
      submitBtn.classList.add('anim-launch');
      const _stopSvg = '<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><rect x="6" y="6" width="12" height="12" rx="2"/></svg>';
      // Wait for the launch keyframe to finish (0.3s) before swapping the
      // arrow out for the stop icon — otherwise the swap happens mid-flight
      // and the user sees nothing fly out.
      setTimeout(() => {
        if (submitBtn.dataset.mode !== 'streaming') return;
        const msgInput = uiModule.el('message');
        const hasQueuedText = !!(msgInput && msgInput.value && msgInput.value.trim());
        submitBtn.innerHTML = hasQueuedText && icons ? icons.send : _stopSvg;
        submitBtn.dataset.phase = hasQueuedText ? 'queue' : 'processing';
        submitBtn.title = hasQueuedText ? 'Queue message' : 'Stop generation';
        submitBtn.classList.remove('anim-launch');
        void submitBtn.offsetWidth;
        submitBtn.classList.add('anim-land');
        submitBtn.addEventListener('animationend', () => submitBtn.classList.remove('anim-land'), { once: true });
      }, 300);
      submitBtn.title = 'Stop generation';
      submitBtn.dataset.mode = 'streaming';
      submitBtn.dataset.phase = 'processing';
      isStreaming = true;
      _setForegroundChatBusy(true);
      _startStallWatchdog();
    } else if (state === 'idle') {
      submitBtn.dataset.mode = '';
      delete submitBtn.dataset.phase;
      submitBtn.classList.remove('recording');
      isStreaming = false;
      _setForegroundChatBusy(false);
      _stopStallWatchdog();
      // Defer to global updater which handles mic/newchat/send modes
      if (window._updateSendBtnIcon) {
        setTimeout(window._updateSendBtnIcon, 50);
      } else {
        var icons = window._odysseusBtnIcons;
        submitBtn.innerHTML = icons ? icons.send : '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M12 19V5M5 12l7-7 7 7"/></svg>';
        submitBtn.title = 'Send message';
        submitBtn.classList.remove('mic-mode', 'newchat-mode');
      }
    }
  }

  // -----------------------------------------------------------------------
  // Slash commands — now in slashCommands.js
  // -----------------------------------------------------------------------

  // API key pattern for the guard in handleChatSubmit
  const API_KEY_RE = /^(sk-[a-zA-Z0-9_\-]{20,}|gsk_[a-zA-Z0-9]{20,}|AIza[a-zA-Z0-9_\-]{30,}|xai-[a-zA-Z0-9]{20,})$/;
  const PLAN_STORAGE_KEY = 'odysseus-active-plan';

  const _queuedAgentRequests = [];
  const QUEUED_AGENT_REQUESTS_KEY = 'odysseus-queued-agent-requests-v1';
  let _queuedDrainTimer = null;
  let _queuedPromoteTimer = null;
  let _queuedRequestSeq = 0;
  let _queuedBubbleHost = null;
  let _pendingApprovedPlan = '';

  function _queuedSessionId() {
    try { return sessionModule?.getCurrentSessionId?.() || ''; } catch (_) { return ''; }
  }

  function _readPersistedQueuedRequests() {
    try {
      const value = JSON.parse(localStorage.getItem(QUEUED_AGENT_REQUESTS_KEY) || '{}');
      return value && typeof value === 'object' ? value : {};
    } catch (_) { return {}; }
  }

  function _persistQueuedRequests() {
    const allMap = new Map(Object.entries(_readPersistedQueuedRequests()));
    const touched = new Set(_queuedAgentRequests.map(item => String(item.sessionId || '')).filter(Boolean));
    const currentSid = _queuedSessionId();
    if (currentSid) touched.add(currentSid);
    for (const sid of touched) {
      if (sid === '__proto__' || sid === 'constructor' || sid === 'prototype') continue;
      const rows = _queuedAgentRequests
        .filter(item => item.sessionId === sid)
        .map(({ id, message, createdAt }) => ({ id, message, createdAt }));
      if (rows.length) allMap.set(sid, rows);
      else allMap.delete(sid);
    }
    try { localStorage.setItem(QUEUED_AGENT_REQUESTS_KEY, JSON.stringify(Object.fromEntries(allMap))); } catch (_) {}
  }

  function _restoreQueuedRequestsForCurrentSession() {
    const sid = _queuedSessionId();
    if (!sid || _queuedAgentRequests.some(item => item.sessionId === sid)) return;
    const saved = _readPersistedQueuedRequests()[sid];
    if (!Array.isArray(saved) || !saved.length) return;
    for (const raw of saved) {
      const message = String(raw?.message || '').trim();
      if (!message) continue;
      const item = {
        id: String(raw?.id || `q${++_queuedRequestSeq}`),
        message,
        createdAt: Number(raw?.createdAt || Date.now()),
        sessionId: sid,
        el: null,
      };
      item.el = _createQueuedBubble(item);
      _queuedAgentRequests.push(item);
    }
    _persistQueuedRequests();
  }

  function _extractPlanText(text) {
    const raw = String(text || '').trim();
    if (!raw) return '';
    const stripped = raw
      .replace(/<think[\s\S]*?<\/think>/gi, '')
      .replace(/<thought[\s\S]*?<\/thought>/gi, '')
      .trim();
    const lines = stripped.split('\n');
    const firstChecklist = lines.findIndex(line => /^\s*(?:[-*]|\d+\.)\s+\[[ x-]\]\s+/i.test(line));
    if (firstChecklist >= 0) return lines.slice(firstChecklist).join('\n').trim();
    const firstPlanHeading = lines.findIndex(line => /^\s{0,3}#{1,4}\s+.*plan/i.test(line) || /^\s*(?:plan|proposed plan)\s*:?$/i.test(line));
    if (firstPlanHeading >= 0) return lines.slice(firstPlanHeading).join('\n').trim();
    return stripped;
  }

  function _getStoredPlan() {
    try { return localStorage.getItem(PLAN_STORAGE_KEY) || ''; } catch (_) { return ''; }
  }

	  function _setStoredPlan(plan) {
	    const text = _extractPlanText(plan);
	    if (!text) return;
	    try { localStorage.setItem(PLAN_STORAGE_KEY, text); } catch (_) {}
	  }

	  function _clearStoredPlan() {
	    try { localStorage.removeItem(PLAN_STORAGE_KEY); } catch (_) {}
	  }

	  function _attachPlanActions(target, plan) {
	    if (!target || !String(plan || '').trim() || target.querySelector('.plan-inline-actions')) return;
	    const actions = document.createElement('div');
	    actions.className = 'plan-inline-actions';
	    actions.innerHTML = `
	      <button type="button" class="plan-inline-execute">
	        <svg width="12" height="12" viewBox="0 0 24 24" fill="currentColor" stroke="none" aria-hidden="true"><polygon points="7 4 20 12 7 20 7 4"></polygon></svg>
	        Execute
	      </button>
	      <button type="button" class="plan-inline-clear">Clear</button>`;
	    actions.querySelector('.plan-inline-execute')?.addEventListener('click', () => {
	      const approved = _getStoredPlan() || _extractPlanText(plan);
	      if (!approved.trim()) return;
	      _pendingApprovedPlan = approved;
	      if (window.__odysseusSetPlanMode) window.__odysseusSetPlanMode(false);
	      if (window.__odysseusSetChatMode) window.__odysseusSetChatMode('agent');
	      _setComposerAndSend('Execute the approved plan.');
	    });
	    actions.querySelector('.plan-inline-clear')?.addEventListener('click', () => {
	      _clearStoredPlan();
	      actions.remove();
	    });
	    (target.querySelector('.body') || target).appendChild(actions);
	  }

  function _openPlanReview() {
    const plan = _getStoredPlan();
    if (!plan) {
      try { uiModule.showToast && uiModule.showToast('No active plan to review'); } catch (_) {}
      return;
    }
    let panel = document.getElementById('plan-review-panel');
    if (!panel) {
      panel = document.createElement('section');
      panel.id = 'plan-review-panel';
      panel.className = 'plan-review-panel';
      panel.setAttribute('role', 'dialog');
      panel.setAttribute('aria-modal', 'false');
      panel.setAttribute('aria-labelledby', 'plan-review-title');
      panel.innerHTML = `
        <div class="plan-review-panel-header">
          <h3 id="plan-review-title">Plan review</h3>
          <button type="button" class="plan-review-close" aria-label="Close plan review" title="Close">×</button>
        </div>
        <pre class="plan-review-content"></pre>
        <div class="plan-review-actions">
          <button type="button" class="plan-review-execute">
            <svg width="12" height="12" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><polygon points="7 4 20 12 7 20 7 4"></polygon></svg>
            Execute plan
          </button>
          <button type="button" class="plan-review-clear">Clear</button>
        </div>`;
      panel.querySelector('.plan-review-close')?.addEventListener('click', () => panel.remove());
      panel.querySelector('.plan-review-clear')?.addEventListener('click', () => {
        _clearStoredPlan();
        panel.remove();
      });
      panel.querySelector('.plan-review-execute')?.addEventListener('click', () => {
        const approved = _getStoredPlan();
        if (!approved.trim()) return;
        _pendingApprovedPlan = approved;
        panel.remove();
        if (window.__odysseusSetPlanMode) window.__odysseusSetPlanMode(false);
        if (window.__odysseusSetChatMode) window.__odysseusSetChatMode('agent');
        _setComposerAndSend('Execute the approved plan.');
      });
      document.body.appendChild(panel);
    }
    const content = panel.querySelector('.plan-review-content');
    if (content) content.innerHTML = _escapeQueueText(plan);
    panel.hidden = false;
    panel.classList.add('is-open');
  }

  // chatRenderer handles the #plan link without importing this module back.
  window.__odysseusOpenPlanReview = _openPlanReview;

  function _escapeQueueText(s) {
    return String(s || '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  }

  function _ensureQueuedBubbleHost() {
    const chatBox = document.getElementById('chat-history');
    if (!chatBox) return null;
    if (_queuedBubbleHost && _queuedBubbleHost.isConnected) return _queuedBubbleHost;
    let host = document.getElementById('chat-queued-bubble-host');
    if (!host) {
      host = document.createElement('div');
      host.id = 'chat-queued-bubble-host';
      host.className = 'chat-queued-bubble-host';
    }
    chatBox.appendChild(host);
    _queuedBubbleHost = host;
    return host;
  }

  function _createQueuedBubble(item) {
    const host = _ensureQueuedBubbleHost();
    if (!host) return null;
    const wrap = document.createElement('div');
    wrap.className = 'msg msg-user msg-user-queued';
    wrap.dataset.queueId = item.id;
    wrap.title = 'Queued - click to send now and stop the current response';
    wrap.innerHTML = `<div class="role">You <span class="queued-pill"><svg width="8" height="8" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><polygon points="6 4 20 12 6 20 6 4"></polygon></svg>Queued</span></div><div class="body">${_escapeQueueText(item.message)}</div>`;
    wrap.addEventListener('click', (ev) => {
      if (ev.target && ev.target.closest && ev.target.closest('button, a, textarea, input')) return;
      _promoteQueuedRequest(item.id);
    });
    host.appendChild(wrap);
    uiModule.scrollHistory();
    return wrap;
  }

  function _removeQueuedRequest(id) {
    const idx = _queuedAgentRequests.findIndex(item => item.id === id);
    if (idx < 0) return null;
    const [item] = _queuedAgentRequests.splice(idx, 1);
    if (item && item.el && item.el.parentNode) item.el.remove();
    _persistQueuedRequests();
    return item;
  }

  function _consumeQueuedRequestStack() {
    const sid = _queuedSessionId();
    const items = _queuedAgentRequests.filter(item => item.sessionId === sid);
    if (!items.length) return null;
    for (let i = _queuedAgentRequests.length - 1; i >= 0; i -= 1) {
      if (_queuedAgentRequests[i].sessionId === sid) _queuedAgentRequests.splice(i, 1);
    }
    items.forEach(item => {
      if (item && item.el && item.el.parentNode) item.el.remove();
    });
    if (_queuedBubbleHost && !_queuedBubbleHost.children.length) {
      _queuedBubbleHost.remove();
      _queuedBubbleHost = null;
    }
    _persistQueuedRequests();
    return {
      id: items.map(item => item.id).join(','),
      message: items.map(item => String(item.message || '').trim()).filter(Boolean).join('\n\n'),
      createdAt: items[0]?.createdAt || Date.now(),
    };
  }

  function _setComposerAndSend(message) {
    const input = uiModule.el('message');
    if (!input) return false;
    input.value = message;
    input.dispatchEvent(new Event('input', { bubbles: true }));
    if (uiModule.autoResize) uiModule.autoResize(input);
    setTimeout(() => {
      handleChatSubmit({ preventDefault() {} }).catch(err => {
        console.error('queued send failed', err);
        try { uiModule.showError && uiModule.showError('Queued send failed: ' + (err?.message || err)); } catch (_) {}
      });
    }, 0);
    return true;
  }

  if (!window.__odysseusImagesMoreBound) {
    window.__odysseusImagesMoreBound = true;
    document.addEventListener('click', (e) => {
      const more = e.target.closest?.('[data-images-more]');
      if (!more) return;
      const gallery = more.closest('.chat-images');
      if (!gallery) return;
      e.preventDefault();
      e.stopPropagation();
      const expanded = gallery.classList.toggle('is-expanded');
      const label = more.querySelector('.chat-image-more-label');
      const count = Number(gallery.dataset.imageCount || 0);
      if (label) label.textContent = expanded ? 'Show less' : `Show ${Math.max(0, count - 2)} more`;
    });
  }
  if (!window.__odysseusFollowupClickBound) {
    window.__odysseusFollowupClickBound = true;
    document.addEventListener('click', (e) => {
      const chip = e.target.closest?.('.followup-chip');
      if (!chip) return;
      e.preventDefault();
      e.stopPropagation();
      const q = chip.getAttribute('data-followup') || chip.textContent.trim();
      if (q) _setComposerAndSend(q);
    });
  }

  function _sendQueuedWhenIdle(item) {
    if (!item) return;
    const trySend = () => {
      if (isStreaming || _sendInFlight) {
        _queuedPromoteTimer = setTimeout(trySend, 220);
        return;
      }
      _queuedPromoteTimer = null;
      _setComposerAndSend(item.message);
    };
    if (_queuedPromoteTimer) clearTimeout(_queuedPromoteTimer);
    _queuedPromoteTimer = setTimeout(trySend, 320);
  }

  function _promoteQueuedRequest(id) {
    if (!_queuedAgentRequests.some(item => item.id === id)) return;
    const item = _consumeQueuedRequestStack();
    if (!item || !item.message) return;
    if (!isStreaming && !_sendInFlight) {
      _setComposerAndSend(item.message);
      return;
    }
    try { uiModule.showToast && uiModule.showToast('Sending queued request now'); } catch (_) {}
    const input = uiModule.el('message');
    const submitBtn = document.querySelector('.send-btn');
    if (input) {
      input.value = '';
      input.dispatchEvent(new Event('input', { bubbles: true }));
    }
    if (submitBtn) submitBtn.click();
    _sendQueuedWhenIdle(item);
  }

  function _queueAgentRequest(message) {
    const msg = String(message || '').trim();
    if (!msg) return false;
    const item = { id: `q${++_queuedRequestSeq}`, message: msg, createdAt: Date.now(), sessionId: _queuedSessionId(), el: null };
    item.el = _createQueuedBubble(item);
    _queuedAgentRequests.push(item);
    _persistQueuedRequests();
    try { uiModule.showToast && uiModule.showToast(_queuedAgentRequests.length === 1 ? 'Queued for after this response' : `${_queuedAgentRequests.length} requests queued`); } catch (_) {}
    return true;
  }

  export function queueStreamingComposerRequest() {
    if (!isStreaming) return false;
    const queuedInput = uiModule.el('message');
    const queuedText = (queuedInput && queuedInput.value || '').trim();
    if (!queuedText) return false;
    if (fileHandlerModule.getPendingCount && fileHandlerModule.getPendingCount()) {
      try { uiModule.showError && uiModule.showError('Finish the current response before queueing messages with attachments.'); } catch (_) {}
      return true;
    }
    if (_queueAgentRequest(queuedText)) {
      queuedInput.value = '';
      queuedInput.dispatchEvent(new Event('input', { bubbles: true }));
      if (uiModule.autoResize) uiModule.autoResize(queuedInput);
      try { window._updateSendBtnIcon && window._updateSendBtnIcon(); } catch (_) {}
    }
    return true;
  }

  function _drainQueuedAgentRequests() {
    _restoreQueuedRequestsForCurrentSession();
    const sid = _queuedSessionId();
    if (isStreaming || _sendInFlight || !_queuedAgentRequests.some(item => item.sessionId === sid)) return;
    if (_queuedDrainTimer) return;
    _queuedDrainTimer = setTimeout(() => {
      _queuedDrainTimer = null;
      if (isStreaming || _sendInFlight || !_queuedAgentRequests.some(item => item.sessionId === _queuedSessionId())) return;
      const next = _consumeQueuedRequestStack();
      if (!next || !next.message) return;
      _setComposerAndSend(next.message);
    }, 180);
  }


  /**
   * Handle chat form submission
   */
  export function sendAgentPrompt(text) {
    const value = String(text || '').trim();
    if (!value) return { ok: false, error: 'Enter a prompt first' };
    if (isStreaming) return { ok: false, error: 'Agent is busy' };
    const inputs = Array.from(document.querySelectorAll('#message'));
    const input = inputs.find((el) => el.offsetParent !== null) || inputs[0];
    if (!input) return { ok: false, error: 'Chat input not available' };
    const form = input.closest('form') || document.getElementById('chat-form');
    const sendBtn = form?.querySelector('.send-btn') || document.querySelector('.send-btn');
    if (!sendBtn) return { ok: false, error: 'Chat send button not available' };
    const agentBtn = document.getElementById('mode-agent-btn');
    if (agentBtn && !agentBtn.classList.contains('active')) agentBtn.click();
    input.value = value;
    input.dispatchEvent(new Event('input', { bubbles: true }));
    input.dispatchEvent(new Event('change', { bubbles: true }));
    sendBtn.click();
    return { ok: true };
  }

  export async function handleChatSubmit(e) {
    e.preventDefault();
    // Cancel research clarification timeout if active
    if (window._researchTimeoutTimer) {
      clearTimeout(window._researchTimeoutTimer);
      window._researchTimeoutTimer = null;
    }
    // Get current session
    const sessionId = sessionModule.getCurrentSessionId();
    const session = sessionModule.getSessions().find(s => s.id === sessionId);
    
    const submitBtn = document.querySelector('.send-btn');
    
    // If compare is active, stop all compare streams
    if (window.compareModule && window.compareModule.isActive()) {
      window.compareModule.handleCompareSubmit();
      return;
    }

    // If currently streaming, keyboard Enter can queue a non-empty composer.
    // Clicking the stop icon should still stop normally, even if text exists.
    if (isStreaming) {
      const queueRequestedAt = Number(window.__odysseusQueueStreamingSubmit || 0);
      const shouldQueueStreamingSubmit = queueRequestedAt && Date.now() - queueRequestedAt < 1200;
      window.__odysseusQueueStreamingSubmit = 0;
      if (shouldQueueStreamingSubmit && queueStreamingComposerRequest()) {
        return;
      }
      if (fileHandlerModule.isUploading && fileHandlerModule.isUploading()) {
        fileHandlerModule.cancelUpload && fileHandlerModule.cancelUpload();
      }
      // Cancel server-side research if in progress
      const _cancelSid = sessionModule.getCurrentSessionId();
      if (_cancelSid && _researchingStreamIds.has(_cancelSid)) {
        fetch(`${API_BASE}/api/research/cancel/${_cancelSid}`, { method: 'POST' }).catch(e => console.warn('Research cancel failed:', e));
        _researchingStreamIds.delete(_cancelSid);
        _clearResearchTimer();
      }
      abortCurrentRequest(true);  // explicit user Stop → also cancel the detached server run

      // Clean up any running agent thread nodes (stop wave animation, remove "running" state)
      document.querySelectorAll('.agent-thread-node.running').forEach(node => {
        if (node._waveInterval) { clearInterval(node._waveInterval); node._waveInterval = null; }
        if (node._elapsedTicker) { clearInterval(node._elapsedTicker); node._elapsedTicker = null; }
        node.classList.remove('running');
        const wave = node.querySelector('.agent-thread-wave');
        if (wave) wave.textContent = '';
        const icon = node.querySelector('.agent-thread-icon');
        if (icon) icon.textContent = '\u25A0'; // stop square
        const statusEl = node.querySelector('.agent-thread-status');
        if (!statusEl) {
          const header = node.querySelector('.agent-thread-header');
          if (header) {
            const s = document.createElement('span');
            s.className = 'agent-thread-status';
            s.textContent = 'stopped';
            header.appendChild(s);
          }
        }
      });
      document.querySelectorAll('.agent-thread.streaming').forEach(t => t.classList.remove('streaming'));

      // Clean up any thinking spinners
      document.querySelectorAll('.agent-thinking-dots').forEach(el => {
        if (el._spinner) el._spinner.destroy();
        el.remove();
      });
      // No text accumulated — remove the empty holder with spinner
      if (currentHolder && !currentAccumulated) {
        if (currentSpinner) { currentSpinner.destroy(); currentSpinner = null; }
        // Empty cancel — keep the assistant bubble around with a "Cancelled
        // by user" indicator and persist a placeholder server-side so the
        // turn survives a refresh instead of vanishing without a trace.
        _renderCancelledBubble(currentHolder);
        currentHolder = null;
        updateSubmitButton('idle', submitBtn);
        const messageInput = uiModule.el('message');
        if (messageInput) messageInput.disabled = false;
        currentAccumulated = '';
        _drainQueuedAgentRequests();
        return;
      }
      // Render whatever was accumulated so far
      if (currentHolder && currentAccumulated) {
        const _activeStopStream = _getForegroundStreamState();
        const _terminalView = _activeStopStream?.finalizeView?.() || null;
        const _stoppedViewHolder = _terminalView?.holder || currentHolder;
        const _viewPreparedByStream = !!_terminalView;
        // The stream finalizer may close a synthetic reasoning tag. Capture the
        // durable raw value only after that canonical terminal preparation.
        const stoppedContent = _terminalView?.raw || currentAccumulated;
        _stoppedViewHolder.dataset.raw = stoppedContent;
        if (!_viewPreparedByStream) {
          _stoppedViewHolder.querySelector('.body').innerHTML = markdownModule.processWithThinking(
            markdownModule.squashOutsideCode(stoppedContent)
          );
        }
        
        // Highlight code blocks
        if (window.hljs) {
          _stoppedViewHolder.querySelectorAll('pre code').forEach((block) => {
            window.hljs.highlightElement(block);
          });
        }
        
        // Add the stopped indicator with continue button
        const stoppedIndicator = document.createElement('div');
        stoppedIndicator.className = 'stopped-indicator';
        const stoppedLabel = document.createElement('span');
        stoppedLabel.textContent = '[Message interrupted]';
        stoppedIndicator.appendChild(stoppedLabel);
        const continueBtn = document.createElement('button');
        continueBtn.className = 'continue-btn resume-btn';
        continueBtn.title = 'Resume response';
        continueBtn.innerHTML = '<span class="resume-btn-label">Resume</span><svg class="resume-btn-icon" width="16" height="16" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="m8 5 10 7-10 7z"></path></svg>';
        const _stoppedHolder = _stoppedViewHolder; // capture before globals are cleared
        continueBtn.addEventListener('click', () => {
          stoppedIndicator.remove();
          _hideUserBubble = true;
          _pendingContinue = _stoppedHolder;
          const msgInput = uiModule.el('message');
          if (msgInput) {
            msgInput.value = 'Continue from where you left off.';
            const sb = document.querySelector('.send-btn');
            if (sb) sb.click();
          }
        });
        stoppedIndicator.appendChild(continueBtn);
        _stoppedViewHolder.querySelector('.body').appendChild(stoppedIndicator);

        // Tell server to mark this message as stopped
        const _sid = sessionModule.getCurrentSessionId();
        if (_sid) fetch(`${API_BASE}/api/session/${_sid}/mark-stopped`, { method: 'POST' }).catch(e => console.warn('mark-stopped failed:', e));

        // Add footer with copy/regen if not already present
        if (!_stoppedViewHolder.querySelector('.msg-footer')) {
          _stoppedViewHolder.dataset.raw = stoppedContent;
          _stoppedViewHolder.appendChild(createMsgFooter(_stoppedViewHolder));
        }

        uiModule.scrollHistory();
      }
      
      // Reset button state
      updateSubmitButton('idle', submitBtn);
      
      // Re-enable message input
      const messageInput = uiModule.el('message');
      if (messageInput) messageInput.disabled = false;
      
      // Clear tracking variables
      currentAccumulated = '';
      currentHolder = null;

      return;
    }

    // --- Send-path entry: block re-clicks between submit and stream start ---
    if (_sendInFlight) return;
    const _sendPerf = _createChatSendPerf();
    const _ttftStartedAt = performance.now();
    _agentSearchPreviewShown = false;
    _sendInFlight = true;
    const approvalForSend = _pendingToolApproval;
    _setForegroundChatBusy(true);
    // Instant visual feedback so the user sees their click was accepted
    // even before the streaming button state kicks in below.
    const _earlyMessageInput = uiModule.el('message');
    if (_earlyMessageInput) _earlyMessageInput.disabled = true;
    if (submitBtn) submitBtn.classList.add('send-pending');
    const _releaseSendFlag = () => {
      _sendInFlight = false;
      _syncForegroundStreamGlobals();
      if (_earlyMessageInput) _earlyMessageInput.disabled = false;
      if (submitBtn) submitBtn.classList.remove('send-pending');
    };

    // --- Setup mode: intercept next message (but let slash commands through) ---
    if (!approvalForSend) {
      const el = uiModule.el;
      const rawMsg = (el('message').value || '').trim();
      const currentSetupMode = slashCommands.getSetupMode();
      if (currentSetupMode && rawMsg && !isCommand(rawMsg)) {
        const mode = currentSetupMode;
        slashCommands.clearSetupMode(mode === 'endpoint-provider' || mode === 'endpoint-key-for-provider');
        el('message').value = '';
        if (window._syncModelPickerAutohide) window._syncModelPickerAutohide();
        if (uiModule.autoResize) uiModule.autoResize(el('message'));
        if (mode === true || mode === 'endpoint') {
          handleSetupInput(rawMsg);
        } else {
          handleSetupWizard(mode, rawMsg);
        }
        _releaseSendFlag();
        return;
      }
      if (currentSetupMode && rawMsg && isCommand(rawMsg)) {
        slashCommands.clearSetupMode();  // Clear setup mode, fall through to slash handler
      }
    }

    const el = uiModule.el;
    const msg = approvalForSend ? '' : el('message').value;
    // Allow empty text when a regen carries over the original message's
    // attachment ids — a photo-only message still has something to send.
    if (!msg.trim() && !approvalForSend && !fileHandlerModule.getPendingCount() && !(_pendingRegenAttachments && _pendingRegenAttachments.length)) { _releaseSendFlag(); return; }

    // --- Slash commands: execute directly without AI (no session needed) ---
    if (!approvalForSend && isCommand(msg.trim())) {
      const handled = await handleSlashCommand(msg.trim());
      if (handled) {
        el('message').value = '';
        if (window._syncModelPickerAutohide) window._syncModelPickerAutohide();
        if (uiModule.autoResize) uiModule.autoResize(el('message'));
        _setForegroundChatBusy(false);
        _releaseSendFlag();
        return;
      }
    }

    // --- Search mode: send the typed text straight to SearXNG ---
    if (!approvalForSend && msg.trim() && !isCommand(msg.trim()) && _isSearchMode()) {
      const searchQuery = msg.trim();
      el('message').value = '';
      if (window._syncModelPickerAutohide) window._syncModelPickerAutohide();
      if (uiModule.autoResize) uiModule.autoResize(el('message'));
      try {
        await slashCommands.runInlineSearch(searchQuery);
      } finally {
        _setForegroundChatBusy(false);
        _releaseSendFlag();
      }
      return;
    }

    let _pendingQuickLookup = null;
    let _autoQuickLookupReply = null;
    let _autoQuickLookupDone = null;
    let _autoQuickLookupController = null;

    const incognitoChkForSend = el('incognito-toggle');
    const isIncognitoForSend = !!(incognitoChkForSend && incognitoChkForSend.checked);

    if (!isIncognitoForSend) {
      await _adoptOpenedSessionBeforeAutoCreate();
    }

    const selectedRouteForSend = (() => {
      try {
        const lastPicked = window.__odysseusLastPickedRoute || null;
        if (lastPicked && lastPicked.model
          && (lastPicked.session_id || null) === (sessionModule.getCurrentSessionId?.() || null)
          && Date.now() - (lastPicked.picked_at || 0) < 10 * 60 * 1000) {
          return {
            model: lastPicked.model || '',
            endpoint_url: lastPicked.endpoint_url || '',
            endpoint_id: lastPicked.endpoint_id || '',
            source: 'last-picked',
          };
        }
        const pending = sessionModule.getPendingChat && sessionModule.getPendingChat();
        if (pending && pending.modelId) {
          return {
            model: pending.modelId || '',
            endpoint_url: pending.url || '',
            endpoint_id: pending.endpointId || '',
            source: pending.source || '',
          };
        }
        return {
          model: sessionModule.getCurrentModel ? (sessionModule.getCurrentModel() || '') : '',
          endpoint_url: sessionModule.getCurrentEndpointUrl ? (sessionModule.getCurrentEndpointUrl() || '') : '',
          endpoint_id: '',
          source: '',
        };
      } catch (_) {
        return { model: '', endpoint_url: '', endpoint_id: '', source: '' };
      }
    })();

    // Materialize pending session (deferred from model click) on first message
    if (sessionModule.hasPendingChat && sessionModule.hasPendingChat()) {
      _sendPerf.mark('pending_session_begin');
      const ok = await sessionModule.materializePendingSession();
      _sendPerf.mark('pending_session_done');
      if (!ok || !sessionModule.getCurrentSessionId()) { _releaseSendFlag(); return; }
    }

    if (!sessionModule.getCurrentSessionId()) {
      // Auto-create a session using default chat config. Always fetch fresh
      // so that a recent Settings change takes effect without a page reload.
      try {
        const pending = sessionModule.getPendingChat && sessionModule.getPendingChat();
        if (pending && pending.url && pending.modelId) {
          const ok = await sessionModule.materializePendingSession();
          if (!ok || !sessionModule.getCurrentSessionId()) { _releaseSendFlag(); return; }
        }
      } catch (_) {}
    }

    if (!sessionModule.getCurrentSessionId()) {
      // Auto-create a session using default chat config. Always fetch fresh
      // so that a recent Settings change takes effect without a page reload.
      try {
        let dc = (typeof window !== 'undefined' && window.__odysseusDefaultChat) || null;
        if (!dc || !dc.endpoint_url || !dc.model) {
          try {
            dc = JSON.parse(localStorage.getItem('odysseus-default-chat-cache') || 'null');
          } catch (_) {}
        }
        try {
          if (!dc || !dc.endpoint_url || !dc.model) {
            _sendPerf.mark('default_chat_fetch_begin');
            const dcRes = await fetch('/api/default-chat');
            dc = await dcRes.json();
            _sendPerf.mark('default_chat_fetch_done');
            if (dc && dc.endpoint_url && dc.model) {
              try {
                window.__odysseusDefaultChat = dc;
                localStorage.setItem('odysseus-default-chat-cache', JSON.stringify(dc));
              } catch (_) {}
            }
          }
        } catch (_) {
          dc = (typeof window !== 'undefined' && window.__odysseusDefaultChat) || null;
        }
        if (dc.endpoint_url && dc.model) {
          _sendPerf.mark('direct_chat_create_begin');
          await sessionModule.createDirectChat(dc.endpoint_url, dc.model, dc.endpoint_id, { source: 'default' });
          _sendPerf.mark('direct_chat_create_done');
          const ok = await sessionModule.materializePendingSession();
          _sendPerf.mark('direct_chat_materialize_done');
          if (!ok || !sessionModule.getCurrentSessionId()) { _releaseSendFlag(); return; }
        } else {
          el('message').value = '';
          if (uiModule.autoResize) uiModule.autoResize(el('message'));
          addMessage('assistant',
            'No chat session active. You can:\n\n' +
            '- Open the model picker in the chat box and pick a model\n' +
            '- Use the `+` button in the model picker to add a model endpoint\n' +
            '- Use `/help` to see all available commands');
          _releaseSendFlag();
          return;
        }
      } catch (e) {
        el('message').value = '';
        if (uiModule.autoResize) uiModule.autoResize(el('message'));
        addMessage('assistant',
          'No chat session active. You can:\n\n' +
          '- Open the model picker in the chat box and pick a model\n' +
          '- Use the `+` button in the model picker to add a model endpoint\n' +
          '- Use `/help` to see all available commands');
        _releaseSendFlag();
        return;
      }
    }

    // --- API key guard: warn if message looks like an API key ---
    if (!approvalForSend && API_KEY_RE.test(msg.trim())) {
      if (!await window.styledConfirm('This looks like an API key. Sending it to the AI could expose it.\n\nDid you mean to use /setup instead?', { confirmText: 'Send anyway', danger: true })) {
        _releaseSendFlag();
        return;
      }
    }


    const messageInput = el('message');
    const originalBtnText = submitBtn ? submitBtn.innerHTML : '';

    // Re-enable the textarea now that we've handed off to the stream: the
    // user wants to compose the next message while the AI is still talking.
    // The `isStreaming` flag is the re-click guard for the send button.
    if (messageInput) messageInput.disabled = false;
    updateSubmitButton('streaming', submitBtn);
    if (submitBtn) submitBtn.classList.remove('send-pending');
    // Per-send generation, reserved SYNCHRONOUSLY before the send gate clears
    // and before the first await: from this instant the superseded send may
    // not clean session state, register, or POST (each checked at its own
    // await boundaries). Session-keyed state (run id, queued Stop, cleanup
    // rights) belongs to the latest generation only. A queued Stop from the
    // superseded send is deliberately left in place, tagged with ITS
    // generation: that send's still-alive POST is the only identity channel
    // able to name its run, so the Stop fires from its own header arrival
    // (see _rememberStreamRunId) even if this replacement dies before fetch.
    const streamSessionId = sessionModule.getCurrentSessionId();
    const streamGeneration = (_streamGenerations.get(streamSessionId) || 0) + 1;
    _streamGenerations.set(streamSessionId, streamGeneration);
    const _sendState = { generation: streamGeneration, abortCtrl: null };
    _sendStates.set(streamSessionId, _sendState);
    // The previous send's run identity dies with its ownership: a Stop after
    // this instant must queue for THIS send, not fire against the old run.
    // (The old send's own queued Stop still works — its flush carries the run
    // id from its header, and its stale generation cannot repopulate this map.)
    _streamRunIds.delete(streamSessionId);
    _streamSessionId = streamSessionId;
    _sendInFlight = false;

    try {
      const pendingSwitch = window.__odysseusModelSwitchPromise;
      if (pendingSwitch && typeof pendingSwitch.then === 'function') {
        await pendingSwitch;
      }
    } catch (_) {}
    // Superseded while awaiting the model switch: the replacement owns the
    // session now, and everything below (state resets, registration, POST)
    // is its business alone.
    if (_streamGenerations.get(streamSessionId) !== streamGeneration) return;

    _terminalSavedStreams.delete(streamSessionId);
    const streamQuery = msg;
    _touchStreamActivity(streamSessionId);

    // Acquire Web Lock to hint browser not to discard this tab while streaming
    if (navigator.locks) {
      navigator.locks.request('odysseus-stream-' + streamSessionId, { mode: 'exclusive', ifAvailable: true }, lock => {
        if (!lock) return; // Another stream already holds a lock — fine
        return new Promise(resolve => { _webLockRelease = resolve; });
      }).catch(e => console.warn('web lock acquire failed:', e)); // Ignore lock errors — best-effort
    }

    // Declare accumulated outside try block so it's accessible in catch
    let accumulated = '';
    // Are we currently inside an unclosed <think> block? Toggled per think/answer
    // cycle so a multi-round agent response (one reasoning phase PER round) wraps each
    // round's reasoning in its own <think>…</think> instead of leaking rounds 2+ as text.
    let _thinkOpen = false;
    let holder = null;
    let finalMeta = null;
    let _canonicalTerminalSaved = false;
    let _streamSawDone = false;
    let spinner = null;
    let timedOut = false;
    let processingProbeTimer = null;
    let processingProbeAbort = null;
    let _renderStream = () => {};
    let _finalizeRoundRender = () => {};
    let _settleTurnRendering = () => {};
    let _finalizeInterruptedView = () => null;
    let _cancelThinkingTimer = () => {};
    let _removeThinkingSpinner = () => {};
    let _flushLiveThinking = () => '';
    let _cancelLiveThinkingWork = () => {};
    // Declared out here, not inside the try: in an ES module a function declared
    // in the try block is scoped to that block, so `catch` (a sibling scope)
    // cannot see it. Calling one from catch throws ReferenceError and kills the
    // rest of the error path — the stream never finalizes and the partial
    // message is lost. Assigned below, alongside the two helpers above.
    let _closeOpenThinkingMarkup = () => {};
    let _endThinkingOnTerminalPath = () => {};
    let timeoutId = null;
    let responseTimeoutCleared = false;
    let clearResponseTimeout = () => {};
    let firstTokenWaitTimers = [];
    let _ttftDisplayTimer = null;
    let _clientTtftSeconds = null;
    let _editorProgress = null;
    const _ttftLabel = (elapsed) => {
      if (_editorProgress) {
        const proposed = Number(_editorProgress.proposed) || 0;
        return `${proposed > 0 ? `${proposed} proposed` : 'Reviewing'} · ${elapsed.toFixed(1)}s`;
      }
      if (elapsed >= 120) return `Still waiting for first token · ${elapsed.toFixed(1)}s`;
      if (elapsed >= 60) return `Model pre-filling context · ${elapsed.toFixed(1)}s`;
      if (elapsed >= 20) return `Waiting for first token · ${elapsed.toFixed(1)}s`;
      return `Processing request · ${elapsed.toFixed(1)}s`;
    };
    const _startTtftDisplay = () => {
      if (_ttftDisplayTimer) clearInterval(_ttftDisplayTimer);
      const update = () => {
        if (!spinner || !spinner.element || (_clientTtftSeconds != null && !_editorProgress)) return;
        spinner.updateMessage(_ttftLabel((performance.now() - _ttftStartedAt) / 1000));
      };
      update();
      _ttftDisplayTimer = setInterval(update, 100);
    };
    const _stopTtftDisplay = () => {
      if (_ttftDisplayTimer) clearInterval(_ttftDisplayTimer);
      _ttftDisplayTimer = null;
    };
    const clearFirstTokenWaitTimers = () => {
      firstTokenWaitTimers.forEach(t => { try { clearTimeout(t); } catch (_) {} });
      firstTokenWaitTimers = [];
    };
    const scheduleFirstTokenWaitMessages = () => {
      clearFirstTokenWaitTimers();
      const steps = [
        [20000, 'Still waiting for first token'],
        [60000, 'Large local model is pre-filling context'],
        [120000, 'Still working - no tokens yet from the model'],
      ];
      firstTokenWaitTimers = steps.map(([ms, text]) => setTimeout(() => {
        if (!accumulated && spinner && spinner.element && !(abortCtrl && abortCtrl.signal.aborted)) {
          spinner.updateMessage(text);
        }
      }, ms));
    };
    const clearProcessingProbe = () => {
      if (processingProbeTimer) {
        clearTimeout(processingProbeTimer);
        processingProbeTimer = null;
      }
      if (processingProbeAbort) {
        try { processingProbeAbort.abort(); } catch (_) {}
        processingProbeAbort = null;
      }
    };

    // Reset tracking variables at start
    currentAccumulated = '';
    currentHolder = null;
    
    let abortCtrl = null;
    let _isAgent = false;  // read by the catch block's timeout message
    let streamingTTS = false;
    try {
      // Re-enable auto-scroll when user sends a message
      uiModule.setAutoScroll(true);
      uiModule.scrollHistoryInstant();
      // Clear completed dot now that user is interacting
      if (sessionModule.clearStreamComplete) sessionModule.clearStreamComplete(sessionModule.getCurrentSessionId());

      // Check for document selection context before consuming display override
      const docSel = !approvalForSend && documentModule
        ? documentModule.getSelectionContext()
        : null;
      if (docSel) {
        const sels = Array.isArray(docSel) ? docSel : [docSel];
        const lineRefs = sels.map(s =>
          s.startLine === s.endLine ? `L${s.startLine}` : `L${s.startLine}-${s.endLine}`
        );
        _displayOverride = `[Doc edit: ${lineRefs.join(', ')}] ${msg}`;
      }

      const userDisplay = _displayOverride || msg;
      _displayOverride = null;
      const skipBubble = _hideUserBubble || !!approvalForSend;
      _hideUserBubble = false;
      // Auto-recovery counter: carries across a turn's auto-continues, but resets
      // when the user genuinely sends a new message (so each task gets a fresh cap).
      // A real user turn (visible bubble) ALWAYS resets the budget — even if a
      // prior auto-continue's deferred click never cleared the pending flag — so a
      // stuck flag can't silently eat the next turn's recovery budget.
      if (!skipBubble) { _autoNudges = 0; _autoContinuePending = false; }
      else if (_autoContinuePending) { _autoContinuePending = false; }
      const _pendingAttachInfo = !approvalForSend && fileHandlerModule.getPendingCount()
        ? fileHandlerModule.getPendingInfo()
        : null;
      // Pre-read importable file contents before upload clears pending files
      const IMPORTABLE_EXT = /\.(txt|py|js|ts|html|htm|css|md|json|csv|yml|yaml|sh|sql|rs|go|java|c|cpp|h|rb|php|xml|jsx|tsx|log|toml|ini|conf|env|vue|svelte|scss|sass|less)$/i;
      const _importableFiles = [];
      if (_pendingAttachInfo && documentModule) {
        const rawFiles = fileHandlerModule.getPendingRaw ? fileHandlerModule.getPendingRaw() : [];
        for (let i = 0; i < _pendingAttachInfo.length; i++) {
          const att = _pendingAttachInfo[i];
          if (IMPORTABLE_EXT.test(att.name) && rawFiles[i]) {
            _importableFiles.push({ info: att, file: rawFiles[i] });
          }
        }
      }
      // The instant lookup card is a first-turn shortcut only. Later turns must
      // be driven by the agent's own web_search decision, never by the composer.
      // Check after session adoption and against session history because a
      // freshly opened chat may not have painted its message bubbles yet.
      const autoLookupText = msg.trim();
      const _currentSession = sessionModule.getSessions
        ? sessionModule.getSessions().find(item => item.id === sessionModule.getCurrentSessionId?.())
        : null;
      const _hasPriorUserMessage = !!document.querySelector('#chat-history .msg-user')
        || Number(_currentSession?.message_count || 0) > 0;
      if (!_hasPriorUserMessage && !approvalForSend && autoLookupText && !isCommand(autoLookupText)
          && !_pendingAttachInfo
          && !(_pendingRegenAttachments && _pendingRegenAttachments.length)) {
        _autoQuickLookupController = new AbortController();
        _pendingQuickLookup = slashCommands.autoQuickLookup(autoLookupText, {
          signal: _autoQuickLookupController.signal,
        });
        _autoQuickLookupDone = _pendingQuickLookup;
      }

      let _userMsgEl = null;
      if (!skipBubble) {
        const _toggleStateForBubble = Storage.loadToggleState();
        const _bubbleMode = (_toggleStateForBubble.mode || 'chat') === 'agent' ? 'agent' : 'chat';
        const _bubbleMeta = _pendingAttachInfo ? { attachments: _pendingAttachInfo } : {};
        _bubbleMeta.interaction_mode = _bubbleMode;
        // The notes this turn carries, as the server records them on the message.
        const _contextNotes = window.notesModule?.contextNotes?.() || [];
        if (_contextNotes.length) _bubbleMeta.context_notes = _contextNotes;
        if (docSel) {
          _bubbleMeta.document_id = documentModule?.getCurrentDocId?.() || '';
          _bubbleMeta.document_selections = Array.isArray(docSel) ? docSel : [docSel];
        }
        _userMsgEl = addMessage('user', userDisplay, null, _bubbleMeta);
      }
      if (_pendingQuickLookup && _userMsgEl) {
        _autoQuickLookupReply = slashCommands.showQuickLookupCard(_pendingQuickLookup, { persist: true });
        _pendingQuickLookup = null;
      }
      _sendPerf.mark('user_bubble_visible');
      messageInput.value = approvalForSend ? (approvalForSend.draft || '') : '';
      messageInput.style.height = '';
      messageInput.dispatchEvent(new Event('input'));
      // Mobile: dismiss the on-screen keyboard after sending. iOS in
      // particular ignores a bare blur() in some cases (or some other
      // listener refocuses straight after), so we temporarily mark the
      // input readonly which forces the keyboard to retract, then blur,
      // then drop the readonly attribute after the keyboard is gone so
      // typing still works for the next message.
      if (window.innerWidth <= 768) {
        try {
          messageInput.setAttribute('readonly', 'readonly');
          messageInput.blur();
          const _dropReadonly = () => { try { messageInput.removeAttribute('readonly'); } catch {} };
          setTimeout(() => {
            // If the blur stuck, the input is no longer the active element —
            // safe to drop readonly now so the next message can be typed.
            // If it did NOT stick (some mobile browsers keep the textarea
            // focused after a programmatic blur), removing readonly here would
            // re-summon the keyboard mid-stream — the "bounce up" that then
            // lingers until the end-of-stream blur. In that case keep readonly
            // on (keyboard stays down) and drop it the moment the user taps to
            // type again, so typing still works without the bounce.
            if (document.activeElement === messageInput) {
              messageInput.addEventListener('pointerdown', _dropReadonly, { once: true });
              messageInput.addEventListener('focus', _dropReadonly, { once: true });
            } else {
              _dropReadonly();
            }
          }, 120);
        } catch {}
      }

      let ids = [];
      if (!approvalForSend) {
        try {
          _sendPerf.mark('upload_begin');
          ids = await fileHandlerModule.uploadPending({ sessionId: sessionModule.getCurrentSessionId() });
          _sendPerf.mark('upload_done');
        } catch(e) {
          console.error('upload failed', e);
          _sendPerf.mark('upload_failed');
        }
      }
      if (_pendingAttachInfo && !ids.length && !(_pendingRegenAttachments && _pendingRegenAttachments.length)) {
        if (_userMsgEl && _userMsgEl.parentNode) _userMsgEl.remove();
        if (fileHandlerModule.wasLastUploadCancelled && !fileHandlerModule.wasLastUploadCancelled()) {
          uiModule.showError && uiModule.showError('Upload failed. Attachment kept so you can retry.');
        }
        updateSubmitButton('idle', submitBtn);
        _releaseSendFlag();
        return;
      }

      // Carry over the original message's file-ids on a regenerate so the new
      // send still references the same photos / docs (and picks up the user's
      // edited OCR text via the server-side .vision cache). Always CONSUME the
      // slot — even when empty / errored — so the regen ids can't bleed into
      // an unrelated next message if uploadPending() above had thrown.
      if (!approvalForSend && _pendingRegenAttachments && _pendingRegenAttachments.length) {
        ids = ids.concat(_pendingRegenAttachments);
      }
      if (!approvalForSend) _pendingRegenAttachments = null;

      // The optimistic user bubble was rendered before the upload assigned ids,
      // so image previews couldn't show (the renderer needs att.id). Now that
      // the upload resolved, stamp the ids — plus width/height for images so
      // the skeleton can size itself to the photo's aspect ratio — and
      // re-render so the thumbnail appears live, no refresh needed.
      if (_userMsgEl && _pendingAttachInfo && ids.length) {
        const _meta = fileHandlerModule.getLastUploadedMeta?.() || [];
        for (let i = 0; i < _pendingAttachInfo.length && i < ids.length; i++) {
          _pendingAttachInfo[i].id = ids[i];
          const _m = _meta[i];
          if (_m) {
            if (_m.width)  _pendingAttachInfo[i].width  = _m.width;
            if (_m.height) _pendingAttachInfo[i].height = _m.height;
          }
        }
        chatRenderer.updateMessageAttachments(_userMsgEl, _pendingAttachInfo);
      }

      // Offer to import text files to document library
      if (_importableFiles.length > 0) {
        const existing = document.getElementById('import-prompt-banner');
        if (existing) existing.remove();
        const banner = document.createElement('div');
        banner.id = 'import-prompt-banner';
        banner.className = 'import-prompt-banner';
        const label = _importableFiles.length === 1
          ? `Import "${_importableFiles[0].info.name}" to document library?`
          : `Import ${_importableFiles.length} files to document library?`;
        const textEl = document.createElement('span');
        textEl.textContent = label;
        banner.appendChild(textEl);
        const importBtn = document.createElement('button');
        importBtn.textContent = 'Import';
        importBtn.addEventListener('click', async () => {
          importBtn.disabled = true;
          importBtn.textContent = 'Importing…';
          const EXT_LANG = {'.py':'python','.js':'javascript','.ts':'typescript','.html':'html','.css':'css','.md':'markdown','.json':'json','.yml':'yaml','.yaml':'yaml','.sh':'bash','.sql':'sql','.rs':'rust','.go':'go','.java':'java','.c':'c','.cpp':'cpp','.rb':'ruby','.php':'php','.xml':'xml','.jsx':'javascript','.tsx':'typescript'};
          let imported = 0;
          for (const { info, file } of _importableFiles) {
            try {
              const content = await file.text();
              const dotIdx = info.name.lastIndexOf('.');
              const title = dotIdx > 0 ? info.name.slice(0, dotIdx) : info.name;
              const ext = dotIdx >= 0 ? info.name.slice(dotIdx).toLowerCase() : '';
              await fetch(`${API_BASE}/api/document`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ title, language: EXT_LANG[ext] || '', content }),
              });
              imported++;
            } catch (e) { console.error('Import failed:', info.name, e); }
          }
          banner.textContent = `Imported ${imported} file${imported !== 1 ? 's' : ''}`;
          setTimeout(() => banner.remove(), 2000);
        });
        banner.appendChild(importBtn);
        const dismissBtn = document.createElement('button');
        dismissBtn.textContent = '\u00d7';
        dismissBtn.className = 'import-prompt-dismiss';
        dismissBtn.setAttribute('aria-label', 'Dismiss');
        dismissBtn.title = 'Dismiss';
        dismissBtn.addEventListener('click', () => banner.remove());
        banner.appendChild(dismissBtn);
        const chatBar = document.querySelector('.chat-input-bar');
        if (chatBar) chatBar.parentNode.insertBefore(banner, chatBar);
        // Auto-dismiss after 15 seconds
        setTimeout(() => { if (banner.parentNode) banner.remove(); }, 15000);
      }

      // Auto-save document editor content before sending so the AI sees latest text
      const activeEmailComposerCtx = documentModule && typeof documentModule.getActiveEmailComposerContext === 'function'
        ? documentModule.getActiveEmailComposerContext()
        : null;
      let activeDocIdForSend = documentModule && typeof documentModule.getChatDocumentId === 'function'
        ? documentModule.getChatDocumentId()
        : null;
      if (activeEmailComposerCtx?.docId) {
        activeDocIdForSend = activeEmailComposerCtx.docId;
      }
      // A minimized/closed editor keeps its document id for tab linking, but it
      // must not be sent as chat context or silently auto-saved on send.
      // isPanelOpen() stays true when the desktop panel is minimized, so also
      // require the pane to be mounted and not inside a minimized/hidden modal.
      const _docPaneForSend = document.getElementById('doc-editor-pane');
      const _docPaneStyleForSend = _docPaneForSend ? window.getComputedStyle(_docPaneForSend) : null;
      const activeDocVisibleForSend = !!(activeDocIdForSend
        && documentModule?.isPanelOpen?.()
        && _docPaneForSend?.isConnected
        && !_docPaneForSend.closest('.modal-minimized, .hidden')
        && _docPaneStyleForSend?.display !== 'none'
        && _docPaneStyleForSend?.visibility !== 'hidden'
        && _docPaneStyleForSend?.opacity !== '0');
      const shouldSaveActiveDoc = !approvalForSend || (
        approvalForSend.document_id
        && approvalForSend.document_id === activeDocIdForSend
      );
      let documentSaved = true;
      if (documentModule && activeDocIdForSend && shouldSaveActiveDoc && activeDocVisibleForSend) {
        try {
          _sendPerf.mark('doc_save_begin');
          documentSaved = await documentModule.saveDocument({
            silent: false,
          });
          _sendPerf.mark('doc_save_done');
        } catch(e) {
          documentSaved = false;
          console.warn('doc auto-save failed', e);
          _sendPerf.mark('doc_save_failed');
        }
      }
      if (approvalForSend && documentSaved === false) {
        _releaseSendFlag();
        return;
      }

      // Inject document selection context only from a visibly open editor.
      let finalMsg = msg;
      if (docSel && activeDocVisibleForSend) {
        const sels = Array.isArray(docSel) ? docSel : [docSel];
        if (sels.length === 1) {
          const s = sels[0];
          const lineRef = s.startLine === s.endLine ? `line ${s.startLine}` : `lines ${s.startLine}-${s.endLine}`;
          finalMsg = `In the document, edit this specific text (${lineRef}):\n\`\`\`\n${s.text}\n\`\`\`\n\nInstruction: ${msg}`;
        } else {
          const parts = sels.map((s, i) => {
            const lineRef = s.startLine === s.endLine ? `line ${s.startLine}` : `lines ${s.startLine}-${s.endLine}`;
            return `Selection ${i + 1} (${lineRef}):\n\`\`\`\n${s.text}\n\`\`\``;
          });
          finalMsg = `In the document, edit these specific sections:\n\n${parts.join('\n\n')}\n\nInstruction: ${msg}`;
        }
      }

      // Apply inject prefix/suffix
      const _inject = presetsModule.getInject ? presetsModule.getInject() : { prefix: '', suffix: '' };
      let _finalMsgWithInject = finalMsg;
      if (_inject.prefix) _finalMsgWithInject = _inject.prefix + ' ' + _finalMsgWithInject;
      if (_inject.suffix) _finalMsgWithInject = _finalMsgWithInject + ' ' + _inject.suffix;

      const fd = new FormData();
      fd.append('message', approvalForSend ? '' : _finalMsgWithInject);
      fd.append('session', streamSessionId);

      const selectedNoteIds = _selectedNoteIdsBySession.get(streamSessionId) || [];
      if(selectedNoteIds.length){
        fd.append('selected_note_ids', JSON.stringify(selectedNoteIds))
      }

      if (approvalForSend) {
        fd.append('tool_approval_id', approvalForSend.approval_id);
        fd.append('tool_approval_decision', approvalForSend.decision);
        if (_pendingToolApproval && _pendingToolApproval.approval_id === approvalForSend.approval_id) {
          _pendingToolApproval = null;
        }
      }
      if (selectedRouteForSend.model) fd.append('selected_model', selectedRouteForSend.model);
      if (selectedRouteForSend.endpoint_url) fd.append('selected_endpoint_url', selectedRouteForSend.endpoint_url);
      if (selectedRouteForSend.endpoint_id) fd.append('selected_endpoint_id', selectedRouteForSend.endpoint_id);
      if (ids.length) fd.append('attachments', JSON.stringify(ids));
      // Auto-save & send active doc ID so the backend sees latest content.
      // Only a visibly open editor may contribute context.
      if (documentModule && activeDocIdForSend && shouldSaveActiveDoc && activeDocVisibleForSend) {
        if (!approvalForSend) {
          try {
            _sendPerf.mark('doc_silent_save_begin');
            await documentModule.saveDocument({ silent: true });
            _sendPerf.mark('doc_silent_save_done');
          } catch (_e) {
            _sendPerf.mark('doc_silent_save_failed');
          }
        }
        fd.append('active_doc_id', activeDocIdForSend);
      }
      // A minimized mobile sheet remains linked to chat even though it is not
      // visually mounted. It may still report its linked id, but the backend
      // treats minimized/closed states as non-context.
      fd.append('active_doc_state', activeDocVisibleForSend
        ? 'visible'
        : (activeDocIdForSend ? 'minimized' : 'none'));
      // Active email context — when an email reader is open, pass its
      // uid/folder/account so "reply", "summarize", "what does this say"
      // resolve to the email the user is actually looking at instead of
      // making the agent invent a new markdown draft with fake headers.
      try {
        const getEmailCtx = window.__odysseusGetActiveEmailContext;
        const emCtx = typeof getEmailCtx === 'function' ? getEmailCtx() : null;
        if (activeDocVisibleForSend && activeEmailComposerCtx && activeEmailComposerCtx.sourceUid) {
          fd.append('active_email_uid', String(activeEmailComposerCtx.sourceUid));
          fd.append('active_email_folder', String(activeEmailComposerCtx.sourceFolder || 'INBOX'));
        } else if (emCtx && emCtx.uid) {
          fd.append('active_email_uid', String(emCtx.uid));
          fd.append('active_email_folder', String(emCtx.folder || 'INBOX'));
          if (emCtx.account) fd.append('active_email_account', String(emCtx.account));
        }
      } catch (_e) { /* best-effort */ }
      // Web toggle: pre-search in Chat mode only. Agent mode should not
      // opportunistically hit SearXNG just because the chat search toggle is
      // on; explicit web/current-info requests are handled by the backend
	      // intent gate.
	      const toggleState = Storage.loadToggleState();
	      const isPlanMode = !!toggleState.plan_mode && !(el('research-toggle') && el('research-toggle').checked);
	      let isAgentMode = (toggleState.mode || 'chat') === 'agent';
	      const isIncognito = isIncognitoForSend;
	      const _messageText = String(msg || '');
	      const _explanatoryQuestion = /^\s*(?:how\s+(?:do|can)\s+i|can\s+you\s+explain|what\s+about|tell\s+me\s+how|show\s+me\s+how)\b/i.test(_messageText);
	      const _directCodeFileTarget = /\b[A-Za-z0-9_./-]+\.(?:py|pyi|js|jsx|ts|tsx|mjs|cjs|vue|svelte|html|css|scss|sass|less|sql|rs|go|java|kt|kts|swift|rb|php|sh|bash|zsh|fish|c|h|cc|cpp|cxx|hpp|json|jsonl|yaml|yml|toml|xml|graphql|proto)\b/i.test(_messageText);
	      const _directCodingIntent = !_explanatoryQuestion && (/\b(?:write|create|add|edit|modify|code|program|implement|build)\b[\s\S]{0,160}\b(?:code|function|class|script|module|component|snippet|program|app|feature|file|command[- ]line|repo(?:sitory)?|codebase|project|website|web\s+app|python|javascript|typescript|html|css|sql|rust|java|go)\b/i.test(_messageText) || (/\b(?:write|create|add|edit|modify|code|program|implement|build)\b/i.test(_messageText) && _directCodeFileTarget));
	      // Shell access is request authority. Generic words such as "source",
	      // "system", "app", "change", or "review" occur in ordinary web and
	      // personal-tool questions. Workspace intent can select Agent mode,
	      // but shell authority still comes from the visible Bash toggle.
	      const _explicitWorkspaceTarget = _directCodeFileTarget || /\b(?:bash|shell|terminal|tmux|pytest|git|docker|container|codebase|repo(?:sitory)?|stacktrace|traceback)\b/i.test(_messageText);
	      const workspaceAgentIntent = !isIncognito && !_explanatoryQuestion && (_directCodingIntent || _explicitWorkspaceTarget);
	      if (isPlanMode || _pendingApprovedPlan) {
	        isAgentMode = true;
	      }
	      if (!isAgentMode && workspaceAgentIntent) {
	        isAgentMode = true;
	      }
      // Auto-escalate to agent mode when a document is visibly open — the user
      // expects the AI to see the document and have tools to edit it. A
      // minimized editor stays linked but does not force agent mode.
      if (!isIncognito && !isAgentMode && documentModule && activeDocVisibleForSend) {
        isAgentMode = true;
      }
	      fd.append('mode', isAgentMode ? 'agent' : 'chat');
	      fd.append('plan_mode', isPlanMode ? 'true' : 'false');
	      if (!isPlanMode && _pendingApprovedPlan) {
	        fd.append('approved_plan', _pendingApprovedPlan.slice(0, 8192));
	        _pendingApprovedPlan = '';
	      }
	      if (el('web-toggle').checked) {
	        if (!isAgentMode) {
	          fd.append('use_web', 'true');
        }
      }
      if (isAgentMode) {
        fd.append('allow_web_search', el('web-toggle').checked ? 'true' : 'false');
      }
	      if (!approvalForSend && el('research-toggle').checked) {
	        fd.append('use_research', 'true');
	        // Research always runs in chat mode — override agent if set
	        fd.set('mode', 'chat');
	        fd.set('plan_mode', 'false');
	      }
      fd.append('allow_bash', el('bash-toggle').checked ? 'true' : 'false');
      const ragChk = el('rag-toggle');
      if (ragChk && !ragChk.checked) {
        fd.append('use_rag', 'false');
      }
      if (isIncognito) {
        fd.append('incognito', 'true');
      }
      const _ws = (Storage.KEYS && Storage.get(Storage.KEYS.WORKSPACE, '')) || '';
      if (_ws) {
        fd.append('workspace', _ws);
      } else if (Storage.KEYS && Storage.get(Storage.KEYS.WORKSPACE_DISABLED, '') === '1') {
        fd.append('workspace_off', 'true');
      }
      if (presetsModule.getSelectedPreset()) {
        fd.append('preset_id', presetsModule.getSelectedPreset());
      }
      try {
        const effort = window.__odysseusGetReasoningEffort ? window.__odysseusGetReasoningEffort() : null;
        if (effort) {
          fd.append('reasoning_effort', effort);
        }
      } catch (_) {}


      // Superseded during preflight (uploads, document saves): a newer send
      // owns the session. Bailing here — before registration and before the
      // POST — keeps this stale send from overwriting the replacement's
      // stream entry or reaching the server last, where agent_runs.start
      // would cancel the newer run in favor of this old one.
      if (_streamGenerations.get(streamSessionId) !== streamGeneration) {
        // The optimistic user bubble is already in the DOM looking sent, but
        // this message never reaches the server. Say so instead of leaving a
        // ghost that vanishes on refresh.
        if (_userMsgEl && _userMsgEl.parentNode) {
          const _notSentNote = document.createElement('div');
          _notSentNote.style.cssText = 'color: var(--color-error); font-style: italic; font-size: 0.85em; padding: 2px 0;';
          _notSentNote.textContent = '[Not sent — superseded by a newer message]';
          _userMsgEl.appendChild(_notSentNote);
        }
        return;
      }
      abortCtrl = new AbortController();
      abortCtrl._reason = '';
      _sendState.abortCtrl = abortCtrl;
      currentAbort = abortCtrl;

	      const _tState = Storage.loadToggleState();
	      _isAgent = (_tState.mode || 'chat') === 'agent' || !!_tState.plan_mode || workspaceAgentIntent;

      // Timeout: 6 min for research and agent mode, 3 min otherwise
      const timeoutMs = el('research-toggle').checked || _isAgent ? RESEARCH_TIMEOUT_MS : DEFAULT_TIMEOUT_MS;
      timeoutId = setTimeout(() => {
        if (!abortCtrl.signal.aborted) {
          timedOut = true;
          abortCtrl._reason = 'timeout';
          if (_streamGenerations.get(streamSessionId) !== streamGeneration) {
            // Superseded send: the session's run id and Stop queue belong to
            // the replacement now. Just kill this hung POST.
            abortCtrl.abort();
            return;
          }
          let abortNow = true;
          try {
            abortNow = _streamRunIds.has(streamSessionId)
              ? _stopExactRun(streamSessionId)
              : _stopExactRun(streamSessionId, abortCtrl);
          } catch (_) {}
          if (abortNow) {
            abortCtrl.abort();
          } else {
            // The Stop is queued on the run-id header, but a request this
            // stalled may never send one. Hard-abort after a short grace so
            // the timeout still guarantees cancellation.
            setTimeout(() => {
              if (!abortCtrl.signal.aborted) abortCtrl.abort();
            }, RUN_ID_ABORT_GRACE_MS);
          }
        }
      }, timeoutMs);
      clearResponseTimeout = () => {
        if (responseTimeoutCleared) return;
        responseTimeoutCleared = true;
        clearTimeout(timeoutId);
      };
      
      const box = el('chat-history');
      // Scope answer reconciliation to this turn without replacing its timeline.
      let _streamTurnMarker = document.createComment('live-stream-turn');
      box.appendChild(_streamTurnMarker);
      holder = document.createElement('div');
      holder.className = 'msg msg-ai streaming';

      // Track holder globally so stop button can access it
      currentHolder = holder;
      _activeStreams.set(streamSessionId, {
        abortCtrl,
        holder,
        query: streamQuery,
        startedAt: Date.now(),
        lastActivity: Date.now(),
        // Resolve the mutable closure at call time: live-thinking helpers are
        // installed after the stream entry is registered.
        cancelViewWork: () => _cancelLiveThinkingWork(),
        finalizeView: () => _finalizeInterruptedView(),
      });
      // Every run cooks in the sidebar, including the currently selected chat.
      // Previously this was marked only after switching to another session,
      // so the common tab-away case had no breathing provider logo.
      if (sessionModule && sessionModule.markStreaming) {
        sessionModule.markStreaming(streamSessionId);
      }
      _syncForegroundStreamGlobals();
      holder._researchQuery = msg; // Store query for notification text
      
      const modelName = _bestKnownStreamModel(selectedRouteForSend) || null;

      let loadingText = 'Initializing...';

      if (el('web-toggle').checked && !_isAgent) {
        const _searchLabel = searchModule ? searchModule.getProviderLabel() : 'web';
        loadingText = `Searching via ${_searchLabel}...<br>
                       <span style="font-size: 0.9em; opacity: 0.8;">
                       Query: "${msg.substring(0, 50)}${msg.length > 50 ? '...' : ''}"<br>
                       Fetching top results...</span>`;
      } else if (el('research-toggle').checked) {
        loadingText = 'Deep research mode active...';
      } else {
        loadingText = 'Processing request...';
      }

      var roleLabel = _modelRouteLabel(modelName, modelName);
      var _charNameInit = presetsModule.getCharacterName ? presetsModule.getCharacterName() : '';
      if (_charNameInit) roleLabel = _charNameInit;
      const roleTs = new Date().toLocaleTimeString([], {hour: '2-digit', minute:'2-digit'});
      holder.innerHTML = `<div class="role">${uiModule.esc(roleLabel)} <span class="role-timestamp">${roleTs}</span></div><div class="body"></div>`;
      holder._requestedModel = modelName;
      holder._actualModel = modelName;
      _applyModelColor(holder.querySelector('.role'), modelName);
      holder.style.position = 'relative';
      
      // Create spinner
      spinner = spinnerModule.create('Initializing', 'right', 'wave');
      currentSpinner = spinner;
      const bodyDiv = holder.querySelector('.body');
      bodyDiv.appendChild(spinner.createElement());
      spinner.start();
      
      // Update spinner message based on mode
      if (el('web-toggle').checked && !_isAgent) {
        spinner.updateMessage('Searching web with ' + (searchModule ? searchModule.getProviderLabel() : 'SearXNG'));
        setTimeout(() => spinner.updateMessage('Processing results'), 1500);
      } else if (el('research-toggle').checked) {
        spinner.updateMessage('Researching');
        setTimeout(() => spinner.updateMessage('Analyzing sources'), 1500);
      } else {
        _startTtftDisplay();
      }
      
      const researchBtn = el('research-toggle-btn');
      if (el('research-toggle').checked && researchBtn) {
        researchBtn.disabled = true;
        researchBtn.classList.remove('active');
      }
      box.appendChild(holder);
      uiModule.scrollHistory();

      const enableResearchBtn = () => {
        if (!researchBtn) return;
        researchBtn.disabled = false;
        researchBtn.classList.toggle('active', el('research-toggle').checked);
      };

      if (el('research-toggle').checked && researchBtn) {
        researchBtn.style.display = 'none';
        // Uncheck research toggle so follow-up messages don't trigger another research
        el('research-toggle').checked = false;
      }

      // User's current UTC offset in minutes (east of UTC). Threaded into
      // the agent so natural-language times like "today at 9pm" are
      // interpreted in YOUR timezone, not the server's.
      const _tzOffsetMin = -new Date().getTimezoneOffset();
      const _tzName = (() => {
        try { return Intl.DateTimeFormat().resolvedOptions().timeZone || ''; }
        catch { return ''; }
      })();
      _sendPerf.mark('chat_stream_post_begin');
      const res = await fetch(`${API_BASE}/api/chat_stream`, {
        method: 'POST',
        body: fd,
        headers: { 'X-Tz-Offset': String(_tzOffsetMin), 'X-Tz-Name': _tzName },
        signal: abortCtrl.signal
      });
      _sendPerf.mark('chat_stream_headers');
      _sendPerf.report('headers_received');
      
      if (!res.ok) {
        clearResponseTimeout();
        if (res.status === 404) {
          // Session was deleted (e.g. by AI) — reload and go to welcome
          holder.remove();
          if (sessionModule) await sessionModule.loadSessions();
          return;
        }
        let errText = `Error ${res.status}`;
        try {
          const errBody = await res.text();
          // Parse nested JSON error if present
          const m = errBody.match(/"message"\s*:\s*"([^"]+)"/);
          if (m) errText = m[1].replace(/\\"/g, '"');
          else if (errBody.length < 200) errText = errBody;
        } catch {}
        // Auto-switch to chat mode for tool-related errors
        if (errText.includes('tool') || errText.includes('auto')) {
          errText = 'This model doesn\'t support agent tools — switched to Chat mode. Try again.';
          const _ab = document.getElementById('mode-agent-btn');
          const _cb = document.getElementById('mode-chat-btn');
          if (_ab && _cb) {
            _ab.classList.remove('active');
            _cb.classList.add('active');
            const _toggle = _ab.closest('.mode-toggle');
            if (_toggle) _toggle.classList.add('mode-chat');
          }
          if (typeof Storage !== 'undefined' && Storage.KEYS) {
            const _st = Storage.getJSON(Storage.KEYS.TOGGLES, {});
            _st.mode = 'chat';
            Storage.setJSON(Storage.KEYS.TOGGLES, _st);
          }
        }
        typewriterInto(holder.querySelector('.body'), errText);
        enableResearchBtn();
        return;
      }
      const streamRunId = res.headers.get('X-Odysseus-Run-Id') || '';
      if (streamRunId) _rememberStreamRunId(streamSessionId, streamRunId, streamGeneration);

      // Mark the chat log busy while streaming so screen readers wait for the
      // settled response instead of announcing every token. Cleared in finally.
      const _chatLog = document.getElementById('chat-history');
      if (_chatLog) _chatLog.setAttribute('aria-busy', 'true');

      const reader = res.body.getReader();
      _sendPerf.mark('reader_ready');
      _sendPerf.report('reader_ready');
      const decoder = new TextDecoder();
      let buffer = '';
      let metrics = null;
      let isThinking = false;
      let thinkingStartTime = null;
      // Streaming TTS: synthesize sentence-by-sentence during streaming
      streamingTTS = !!(window.aiTTSManager && window.aiTTSManager.autoPlay && window.aiTTSManager.available);
      if (streamingTTS) window.aiTTSManager.streamingStart(holder);
      // Multi-bubble agent tracking
      let roundHolder = holder;       // Current AI text bubble (changes per round)
      let roundText = '';             // Text accumulated for current round
      let roundReplyText = null;      // Reply-only text after a thinking transition
      let currentToolBubble = null;   // Current tool execution bubble
      let lastToolThread = null;      // Visible tool timeline for tool-only turns
      let finishEditorButton = null;
      const clearFinishEditorButton = () => {
        finishEditorButton?.remove();
        finishEditorButton = null;
      };
      const offerFinishEditorTurn = () => {
        if (finishEditorButton || !lastToolThread || !_streamRunIds.get(streamSessionId)) return;
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'continue-btn resume-btn agent-finish-editor';
        button.textContent = 'Finish with these';
        button.title = 'Stop generating after the completed document work; keep the saved edits and suggestions';
        button.addEventListener('click', async () => {
          const runId = _streamRunIds.get(streamSessionId);
          if (!runId) return;
          button.disabled = true;
          button.textContent = 'Finishing…';
          try {
            const response = await fetch(`${API_BASE}/api/chat/finish/${encodeURIComponent(streamSessionId)}`, {
              method: 'POST', credentials: 'same-origin',
              headers: { 'X-Odysseus-Run-Id': runId },
            });
            const result = await response.json();
            if (!response.ok || !result.accepted) throw new Error('The run has already finished or changed');
          } catch (error) {
            button.disabled = false;
            button.textContent = 'Finish with these';
            uiModule?.showError?.(error.message || 'Could not finish this run');
          }
        });
        lastToolThread.appendChild(button);
        finishEditorButton = button;
      };
      let roundFinalized = false;     // Whether current round's text is finalized
      let terminalFinalResponseRendered = false; // final_response already rendered the canonical bubble
      let roundFinalization = null;   // Terminal owner/result for the current round
      let lastContentRoundHolder = null; // Last non-empty round for an empty continuation Stop
      let _sourcesHtml = '';          // Sources box HTML to prepend to body
      let _sourcesExpanded = false;   // Track if user expanded sources during stream
      let _sourcesData = null;        // Raw sources data for rebuilding
      let _followupsData = null;      // Post-search follow-up suggestions
      let _imagesData = null;         // Image results for a web-search turn
      let _sourcesType = '';          // 'web' or 'research'
      let _findingsData = null;      // Raw findings data for collapsible box
      const _generatedImagesForTurn = [];
      function _rememberGeneratedImage(data) {
        const imageUrl = data?.image_url || data?.url || '';
        if (!imageUrl) return;
        const imageKey = String(data.image_id || imageUrl);
        if (_generatedImagesForTurn.some(x => String(x.image_id || x.image_url || x.url) === imageKey || x.image_url === imageUrl || x.url === imageUrl)) return;
        _generatedImagesForTurn.push({ ...data, image_url: imageUrl, url: imageUrl });
      }
      // _keepResearchOn removed — clarification state now persisted server-side via DB mode
      function _metricsTargetForTurn() {
        const visibleRound = (roundHolder && roundHolder.style.display !== 'none') ? roundHolder : null;
        const visibleText = visibleRound ? (visibleRound.querySelector('.body')?.textContent || '').trim() : '';
        if (lastToolThread && lastToolThread.isConnected && (!visibleRound || !visibleText || visibleText === 'Done.')) {
          return lastToolThread;
        }
        return visibleRound || holder;
      }
      let _savedAssistantMessageId = '';
      const _turnRendering = createTurnRendering({ root: box, start: _streamTurnMarker });
      _settleTurnRendering = () => _turnRendering.settle();
      function _rememberTerminalThinking(text, elapsed = null) {
        const think = String(text || '').trim();
        if (!think) return;
        _terminalThinkingText = think;
        _terminalThinkingElapsed = elapsed || null;
      }
      function _terminalAnswerHtml(text, body, thinkingText = null, thinkingElapsed = null) {
        const expanded = _sourcesExpanded || !!body?.querySelector('.sources-content.expanded');
        let source = String(text ?? '');
        const think = String(thinkingText === null ? _terminalThinkingText : (thinkingText || '')).trim();
        const elapsed = thinkingElapsed === null ? _terminalThinkingElapsed : thinkingElapsed;
        if (think && !_suppressThinkingForPersona() && !/<\s*(?:think|thinking|thought)\b/i.test(source)) {
          source = '<think' + (elapsed ? ` time="${esc(String(elapsed))}"` : '') + '>'
            + think + '</think>\n\n' + source;
        }
        return (_sourcesData ? _buildSourcesBox(_sourcesData, _sourcesType, expanded) : '')
          + markdownModule.processWithThinking(markdownModule.squashOutsideCode(markdownModule.normalizeThinkingMarkup(_streamDisplayText(source, { final: _docFenceOpened }))))
          + (_findingsData ? chatRenderer.buildFindingsBox(_findingsData) : '');
      }
      function _renderTerminalAnswer(text, messageId = '', renderOwner, replacementScope, force = false, thinkingText = null, thinkingElapsed = null) {
        if (!force && renderOwner && !_turnRendering.accepts({ type: 'final_response', render_owner: renderOwner, replacement_scope: replacementScope })) return false;
        _ensureVisibleRoundForDelta();
        const body = roundHolder?.querySelector('.body');
        if (!body) return false;
        const html = _terminalAnswerHtml(text, body, thinkingText, thinkingElapsed);
        const result = _turnRendering.render({
          body, html, raw: text, messageId, render_owner: renderOwner, replacement_scope: replacementScope, force,
        });
        if (result.changed && window.hljs) body.querySelectorAll('pre code').forEach(block => window.hljs.highlightElement(block));
        if (result.accepted) _turnRendering.settle();
        return result.accepted;
      }
      async function _replaceLiveTurnWithSavedAssistantMessage(_attempt = 0) {
        if (!streamSessionId || !_savedAssistantMessageId) return false;
        const isCurrent = () => (
          sessionModule.getCurrentSessionId() === streamSessionId
          && _streamGenerations.get(streamSessionId) === streamGeneration
          && _streamTurnMarker?.parentNode === box
        );
        if (!isCurrent()) return false;
        try {
          const res = await fetch(`${API_BASE}/api/history/${encodeURIComponent(streamSessionId)}?limit=12`, {
            credentials: 'same-origin',
          });
          if (!res.ok || !isCurrent()) return false;
          const data = await res.json();
          if (!isCurrent()) return false;
          const saved = (Array.isArray(data.history) ? data.history : []).find(msg => (
            msg?.role === 'assistant'
            && String(msg.metadata?._db_id || '') === _savedAssistantMessageId
          ));
          if (!saved && _attempt < 4) {
            await new Promise(resolve => setTimeout(resolve, 100 * (_attempt + 1)));
            return _replaceLiveTurnWithSavedAssistantMessage(_attempt + 1);
          }
          if (!saved || !String(saved.content || '').trim()) return false;
          const scrollSnapshot = uiModule.captureHistoryScroll?.();
          const rendered = _renderTerminalAnswer(saved.content, _savedAssistantMessageId, saved.metadata?.render_owner, 'turn', true, saved.metadata?.thinking || null, saved.metadata?.thinking_time || null);
          uiModule.restoreHistoryScroll?.(scrollSnapshot);
          if (rendered) _repinChatIfFollowing({ force: true });
          if (rendered) _streamTurnMarker.remove();
          return rendered;
        } catch (err) {
          console.warn('Failed to reconcile saved assistant answer:', err);
          return false;
        }
      }
      // Insert sources box as a stable DOM node that won't be replaced during streaming.
      // Returns the content container to use for innerHTML updates.
      function _ensureStreamLayout(body) {
        if (!body) return body;
        // Sources are deferred to final render — don't insert during streaming
        // Ensure a stable content div exists for text content
        var contentDiv = body.querySelector('.stream-content');
        if (!contentDiv) {
          contentDiv = document.createElement('div');
          contentDiv.className = 'stream-content';
          body.appendChild(contentDiv);
        }
        return contentDiv;
      }
      function _ensureVisibleRoundForDelta() {
        if (!roundHolder || roundHolder.style.display !== 'none') return;
        if (sessionModule.getCurrentSessionId && sessionModule.getCurrentSessionId() !== streamSessionId) return;
        const box = document.getElementById('chat-history');
        if (!box) {
          roundHolder.style.display = '';
          return;
        }
        const newWrap = document.createElement('div');
        newWrap.className = 'msg msg-ai msg-continuation streaming';
        const newRole = document.createElement('div');
        newRole.className = 'role';
        const metaS = sessionModule.getSessions().find(s => s.id === streamSessionId);
        inheritModelRouteState(holder, roundHolder, newWrap, metaS?.model || modelName);
        const requested = newWrap._requestedModel;
        const actual = newWrap._actualModel;
        newRole.textContent = _modelRouteLabel(
          requested,
          actual,
          newWrap._requestedEndpointLabel,
          newWrap._actualEndpointLabel,
          newWrap._requestedEndpointId,
          newWrap._actualEndpointId,
        ) || '';
        _applyModelColor(newRole, actual);
        newWrap.appendChild(newRole);
        const newBody = document.createElement('div');
        newBody.className = 'body';
        newWrap.appendChild(newBody);
        box.appendChild(newWrap);
        if (lastToolThread && lastToolThread.isConnected) lastToolThread.classList.add('has-bottom');
        roundHolder = newWrap;
        roundText = '';
        roundReplyText = null;
        roundFinalized = false;
        terminalFinalResponseRendered = false;
        roundFinalization = null;
        isThinking = false;
        _thinkingMode = null;
        _cancelThinkingGrace();
        _thinkingAnalysisGate.reset();
        _roundDisplayProjector.reset();
        _replyDisplayProjector.reset();
        _terminalThinkingText = '';
        _terminalThinkingElapsed = null;
        _docFenceOpened = false;
      }
      const esc = uiModule.esc;
      // Remove thinking spinner helper
      let _thinkingSpinnerEl = null;
      _removeThinkingSpinner = () => {
        const el = _thinkingSpinnerEl;
        if (el) {
          if (el._spinner) el._spinner.destroy();
          el.remove();
        }
        _thinkingSpinnerEl = null;
      };

      // Tool-aware thinking spinner
      let _lastToolName = '';
      const _searchIcon = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" style="vertical-align:-2px;margin-right:4px"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg>';
      const _toolLabels = {
        'web_search': 'Searching',
        'bash': 'Running',
        'python': 'Running',
        'read_document': 'Reading',
        'edit_file': 'Editing',
        'read_file': 'Reading',
        'write_file': 'Writing',
        'create_document': 'Writing',
        'edit_document': 'Editing',
        'update_document': 'Rewriting',
        'suggest_document': 'Reviewing',
        'list_files': 'Browsing',
        'image_gen': 'Generating',
        'generate_image': 'Generating',
        'manage_memory': 'Remembering',
        'save_memory': 'Remembering',
        'search_memory': 'Recalling',
        'manage_session': 'Organizing',
        'deep_research': 'Researching',
        'list_models': 'Browsing',
        'ui_control': 'Adjusting',
        'mcp__email__list_emails': 'Checking email',
        'mcp__email__read_email': 'Reading email',
        'mcp__email__search_emails': 'Searching email',
        'list_emails': 'Checking email',
        'read_email': 'Reading email',
        'search_emails': 'Searching email',
      };
      const _toolIcons = {
        'web_search': _searchIcon,
        'web_fetch': _searchIcon,
      };

      function _safeExternalToolUrl(raw) {
        const value = String(raw || '').trim();
        if (!value) return '';
        try {
          const parsed = new URL(value.includes('://') ? value : `https://${value}`);
          if (parsed.protocol === 'http:' || parsed.protocol === 'https:') return parsed.href;
        } catch (_) {}
        return '';
      }

      function _webFetchUrlFromCommand(command) {
        const raw = String(command || '').trim();
        if (!raw) return '';
        try {
          const args = JSON.parse(raw);
          return _safeExternalToolUrl(args && args.url);
        } catch (_) {
          return _safeExternalToolUrl(raw.split(/\s+/)[0]);
        }
      }

      function _webSearchQueryFromCommand(command) {
        const raw = String(command || '').trim();
        if (!raw) return '';
        try {
          const args = JSON.parse(raw);
          if (args && typeof args.query === 'string') return args.query.trim();
          if (args && Array.isArray(args.queries) && args.queries.length) return String(args.queries[0] || '').trim();
        } catch (_) {}
        return raw;
      }

      function _searxngSearchUrl(query) {
        const q = String(query || '').trim();
        if (!q) return '';
        try {
          const url = new URL('/search/web', window.location.origin);
          url.search = '';
          url.hash = '';
          url.searchParams.set('q', q);
          return url.href;
        } catch (_) {
          return '';
        }
      }

      function _toolHeaderLinkHtml(url, title = 'Open link') {
        const href = _safeExternalToolUrl(url);
        if (!href) return '';
        return `<a class="agent-thread-header-link" href="${uiModule.esc(href)}" target="_blank" rel="noopener noreferrer" title="${uiModule.esc(title)}" aria-label="${uiModule.esc(title)}"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"/><path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"/></svg></a>`;
      }

      function _toolHeaderHashLinkHtml(hash, title = 'Open item', iconHtml = '', className = '') {
        const href = String(hash || '').trim();
        if (!/^#(?:event|note|email|document|task|research|skill)-[A-Za-z0-9_.:-]+$/.test(href)) return '';
        const cls = `agent-thread-header-link${className ? ' ' + className : ''}`;
        return `<a class="${uiModule.esc(cls)}" href="${uiModule.esc(href)}" title="${uiModule.esc(title)}" aria-label="${uiModule.esc(title)}">${iconHtml || '<span aria-hidden="true">↗</span>'}</a>`;
      }

      function _calendarEventUidFromToolData(command, data) {
        const direct = String((data && data.uid) || '').trim();
        if (direct) return direct;
        const events = data && Array.isArray(data.events) ? data.events : [];
        if (events.length === 1 && events[0] && events[0].uid) return String(events[0].uid).trim();
        const text = `${command || ''}\n${(data && data.output) || ''}\n${(data && data.anchor) || ''}`;
        const match = text.match(/#event-([A-Za-z0-9_.:-]+)/);
        return match ? match[1] : '';
      }

      function _emailSearchResults(args = {}, data = null) {
        const raw = [data && data.output, data && data.response, data && data.results, data && data.content]
          .filter(v => v !== undefined && v !== null).map(String).join('\n');
        const text = raw.replace(/\\n/g, '\n');
        const results = [];
        for (const block of text.split(/\n(?=\s*\d+\.\s+)/)) {
          const uidMatch = block.match(/\bUID:\s*(\d+)\b/i);
          if (!uidMatch) continue;
          const folderMatch = block.match(/\bFolder:\s*([^\r\n]+)/i);
          const accountMatch = block.match(/\bAccount:\s*[^\r\n<]*<([^>\r\n]+)>/i);
          const subjectMatch = block.match(/^\s*\d+\.\s+(?:\*\*)?(.+?)(?:\*\*)?\s*$/m);
          results.push({
            uid: uidMatch[1],
            folder: (folderMatch ? folderMatch[1].trim() : '') || String(args?.folder || 'INBOX'),
            account: (accountMatch ? accountMatch[1].trim() : '') || String(args?.account || args?.account_id || ''),
            subject: subjectMatch ? subjectMatch[1].replace(/\*\*/g, '').replace(/\\"/g, '"').replace(/\s+/g, ' ').trim() : '',
          });
        }
        if (!results.length && /^\d+$/.test(String(args?.uid || '').trim())) {
          results.push({ uid: String(args.uid).trim(), folder: String(args.folder || 'INBOX'), account: String(args.account || args.account_id || ''), subject: '' });
        }
        return results;
      }

      function _emailSearchResultTarget(args = {}, data = null) {
        const result = _emailSearchResults(args, data)[0];
        if (!result) return null;
        const clean = value => String(value || '').replace(/[^A-Za-z0-9_.@-]/g, '_');
        const id = [clean(result.folder), result.uid, result.account ? clean(result.account) : ''].filter(Boolean).join(':');
        return { ...result, href: `#email-${id}` };
      }

      function _emailResultLinksHtml(results) {
        return (results || []).slice(0, 6).map(result => {
          const clean = value => String(value || '').replace(/[^A-Za-z0-9_.@-]/g, '_');
          const href = result.href || `#email-${[clean(result.folder), result.uid, result.account ? clean(result.account) : ''].filter(Boolean).join(':')}`;
          const label = result.subject || `UID ${result.uid}`;
          return `<a class="agent-thread-summary agent-thread-summary-link" href="${uiModule.esc(href)}" title="Open ${uiModule.esc(result.folder)} · UID ${uiModule.esc(result.uid)}">${uiModule.esc(label)}</a>`;
        }).join('<span class="agent-thread-result-sep"> · </span>');
      }

      function _emailToolHash(args = {}, data = null) {
        const uid = String((data && data.uid) || args.uid || '').trim();
        if (!/^\d+$/.test(uid)) return '';
        const folder = String((data && data.folder) || args.folder || 'INBOX').trim() || 'INBOX';
        const account = String((data && (data.account_id || data.account)) || args.account_id || args.account || '').trim();
        const clean = value => String(value || '').replace(/[^A-Za-z0-9_.@-]/g, '_');
        return `#email-${[clean(folder), uid, clean(account)].filter(Boolean).join(':')}`;
      }

      function _toolDisplayInfo(tool, command, data = null) {
        const rawTool = String(tool || '');
        const lower = rawTool.toLowerCase();
        let args = null;
        try { args = JSON.parse(command || '{}'); } catch (_) {}
        if (lower === 'web_search' || lower.endsWith('web_search') || lower.includes('__web_search')) {
          const q = _webSearchQueryFromCommand(command);
          return {
            label: '',
            commandHtml: q
              ? `<span class="agent-thread-summary">${uiModule.esc(q)}</span>`
              : '',
          };
        }
        if (lower === 'web_fetch' || lower.endsWith('web_fetch') || lower.includes('__web_fetch')) {
          const url = _webFetchUrlFromCommand(command);
          return {
            label: data?.screenshot ? 'Browser' : '',
            headerActionHtml: _toolHeaderLinkHtml(url, 'Open fetched page'),
            commandHtml: url
              ? `<a class="agent-thread-summary agent-thread-summary-link" href="${uiModule.esc(url)}" target="_blank" rel="noopener noreferrer" title="Open ${uiModule.esc(url)}">${uiModule.esc(url)}</a>`
              : '',
          };
        }
        if (lower === 'manage_calendar' || lower.endsWith('manage_calendar')) {
          const action = args && args.action ? String(args.action).toLowerCase() : '';
          const summary = args && args.summary ? String(args.summary) : '';
          const start = args && args.start ? String(args.start).slice(0, 10) : '';
          const end = args && args.end ? String(args.end).slice(0, 10) : '';
          const uid = _calendarEventUidFromToolData(command, data || {});
          const actionLabel = action.includes('create') ? 'Create event'
            : action.includes('update') ? 'Update event'
            : action.includes('delete') ? 'Delete event'
            : 'Check calendar';
          const rangeSummary = start && end ? `${start} to ${end}` : '';
          return {
            label: actionLabel,
            // The calendar glyph is rendered as the action link itself.
            headerActionHtml: '',
            commandHtml: summary
              ? `<div class="agent-thread-summary">${uiModule.esc(summary)}</div>`
              : rangeSummary
                ? `<div class="agent-thread-summary">${uiModule.esc(rangeSummary)}</div>`
                : '',
          };
        }
        const emailTool = lower.includes('email');
        if (emailTool && (lower.includes('read_email') || lower.endsWith('read_email'))) {
          const uid = args && args.uid ? String(args.uid) : '';
          const folder = args && args.folder ? String(args.folder) : 'INBOX';
          const href = _emailToolHash(args || {}, data);
          return {
            label: uid ? `Read email UID ${uid}` : 'Read email',
            headerActionHtml: href
              ? _toolHeaderHashLinkHtml(href, 'Open this email')
              : '',
            commandHtml: uid
              ? `<a class="agent-thread-summary agent-thread-summary-link" href="${uiModule.esc(href || `#email-${uid}`)}" title="Open this email">UID ${uiModule.esc(uid)} · ${uiModule.esc(folder)}</a>`
              : '',
          };
        }
        if (emailTool && (lower.includes('list_emails') || lower.endsWith('list_emails'))) {
          const max = args && args.max_results ? String(args.max_results) : '';
          const folder = args && args.folder ? String(args.folder) : 'INBOX';
          const bits = [folder, max ? `${max} latest` : 'latest'].filter(Boolean).join(' · ');
          const results = _emailSearchResults(args || {}, data);
          const first = _emailSearchResultTarget(args || {}, data);
          const links = _emailResultLinksHtml(results);
          return {
            label: 'Check email',
            headerActionHtml: first ? _toolHeaderHashLinkHtml(first.href, 'Open found email') : '',
            commandHtml: `<div class="agent-thread-summary">${uiModule.esc(bits)}</div>` +
              (links ? `<div class="agent-thread-email-results">${links}</div>` : ''),
          };
        }
        if (emailTool && (lower.includes('search_emails') || lower.endsWith('search_emails'))) {
          const q = args && args.query ? String(args.query) : '';
          const results = _emailSearchResults(args || {}, data);
          const first = _emailSearchResultTarget(args || {}, data);
          const links = _emailResultLinksHtml(results);
          return {
            label: 'Search email',
            headerActionHtml: first ? _toolHeaderHashLinkHtml(first.href, 'Open found email') : '',
            commandHtml: (q ? `<div class="agent-thread-summary">${uiModule.esc(q)}</div>` : '') +
              (links ? `<div class="agent-thread-email-results">${links}</div>` : ''),
          };
        }
        return { label: '', commandHtml: noteEditCommandHtml(tool, command, data) };
      }

      function _suppressRawToolOutput(tool, ok) {
        if (!ok) return false;
        const lower = String(tool || '').toLowerCase();
        if (lower === 'manage_calendar' || lower.endsWith('manage_calendar')) return true;
        return (
          lower.includes('email')
          && (
            lower.includes('list_emails')
            || lower.includes('search_emails')
            || lower.includes('read_email')
            || lower.includes('download_attachment')
            || lower.includes('scan_spam')
            || lower.includes('scan_email_unsubscribes')
          )
        );
      }

      function _thinkingLabel() {
        if (!_lastToolName) {
          return 'Thinking';
        }
        // Check exact match first, then prefix match
        const lower = _lastToolName.toLowerCase();
        if (_toolLabels[lower]) return _toolLabels[lower];
        for (const [key, label] of Object.entries(_toolLabels)) {
          if (lower.includes(key) || key.includes(lower)) return label;
        }
        return 'Thinking';
      }

      function _showThinkingSpinner(label) {
        if (sessionModule.getCurrentSessionId && sessionModule.getCurrentSessionId() !== streamSessionId) return;
        const chatBox = document.getElementById('chat-history');
        if (!chatBox) return;
        if (_thinkingSpinnerEl || chatBox.querySelector('.agent-thinking-dots')) return;
        const _thinkMsg = document.createElement('div');
        _thinkMsg.className = 'msg msg-ai agent-thinking-dots';
        const _thinkBody = document.createElement('div');
        _thinkBody.className = 'body';
        const _ts = spinnerModule.create(label || 'Thinking', 'right', 'wave');
        _thinkBody.appendChild(_ts.createElement());
        _ts.start(120);
        _thinkMsg._spinner = _ts;
        _thinkMsg.appendChild(_thinkBody);
        _thinkingSpinnerEl = _thinkMsg;
        chatBox.appendChild(_thinkMsg);
        uiModule.scrollHistory();
      }

      function _replaceThinkingSpinner(label) {
        _removeThinkingSpinner();
        _showThinkingSpinner(label);
      }

      // Show waiting feedback only between tool rounds, never infer thinking
      // from a text pause (which also occurs while a finished reply is saved).
      let _toolPauseTimer = null;
      function _scheduleToolWaitSpinner() {
        if (_toolPauseTimer) clearTimeout(_toolPauseTimer);
        _toolPauseTimer = setTimeout(() => {
          const active = _activeStreams.get(streamSessionId);
          const isVisible = !(sessionModule.getCurrentSessionId && sessionModule.getCurrentSessionId() !== streamSessionId);
          _toolPauseTimer = null;
          if (active?.abortCtrl === abortCtrl && !abortCtrl?.signal?.aborted
              && !_streamSawDone && isVisible && !_thinkingSpinnerEl) {
            _showThinkingSpinner(_thinkingLabel());
          }
        }, 400);
      }
      _cancelThinkingTimer = () => {
        if (_toolPauseTimer) { clearTimeout(_toolPauseTimer); _toolPauseTimer = null; }
      };

      // Document streaming state (text-fence detection)
      let _docFenceOpened = false;
      const _thinkingAnalysisGate = createThinkingAnalysisGate({
        startsWithReasoningPrefix: markdownModule.startsWithReasoningPrefix,
      });
      const _roundDisplayProjector = createIncrementalDisplayProjector(_streamDisplayText);
      const _replyDisplayProjector = createIncrementalDisplayProjector(_streamDisplayText);
      let _thinkingMode = null;
      let _thinkingRecheckAt = 0;
      let _thinkingGraceTimer = null;
      let _liveThinkSection = null;
      let _liveThinkContent = null;
      let _liveThinkInner = null;
      let _liveThinkHeader = null;
      let _liveThinkSpinnerSlot = null;
      let _liveThinkTimerEl = null;
      let _liveThinkSpinner = null;
      let _liveThinkTokenCount = 0;
      let _liveThinkToggle = null;
      let _liveThinkDomId = null;
      let _terminalThinkingText = '';
      let _terminalThinkingElapsed = null;
      let _liveThinkRenderThrottle = null;
      let _liveThinkLatestText = '';
      let _liveThinkTimerId = null;
      let _liveThinkReducedMotion = false;

      function _estimateThinkingTokens(text) {
        const clean = (text || '').trim();
        if (!clean) return 0;
        return Math.max(1, Math.ceil(clean.length / 4));
      }

      function _formatThinkStats(seconds, tokenCount) {
        const time = seconds ? seconds + 's' : '';
        const tokens = tokenCount ? tokenCount + ' tok' : '';
        return time && tokens ? time + ' · ' + tokens : (time || tokens);
      }

      function _stripThinkingWrappers(text) {
        return text
          .replace(/<\|channel>thought\s*\n?/gi, '')
          .replace(/<\|channel>response\s*\n?/gi, '')
          .replace(/<channel\|>/gi, '')
          .replace(/^\s*Thinking(?:\s+Process)?:\s*/i, '');
      }

      // While thinking is still open, every think tag in the round is noise, so
      // strip them all. Do NOT slice from the first <think> to the first </think>:
      // the false-close detection below deliberately keeps us in the thinking
      // state for `<think>The</think>` followed by real thinking left untagged,
      // and slicing would pin the live box to "The" for the rest of the stream.
      function _liveThinkingText(text) {
        const normalized = markdownModule.normalizeThinkingMarkup(_streamDisplayText(text || ''));
        return _stripThinkingWrappers(stripLiveThinkingTags(normalized));
      }

      // Once thinking has closed, the reply that follows </think> must not leak
      // into the thinking box, so go through extractThinkingBlocks — it already
      // collapses the false-close pattern and merges every block into one.
      function _closedThinkingText(text) {
        const normalized = markdownModule.normalizeThinkingMarkup(_streamDisplayText(text || ''));
        const blocks = markdownModule.extractThinkingBlocks
          ? markdownModule.extractThinkingBlocks(normalized)?.thinkingBlocks
          : null;
        if (blocks?.length) return _stripThinkingWrappers(blocks.join('\n\n'));
        return _liveThinkingText(text);
      }

      function _commitLiveThinkingText(text) {
        _liveThinkLatestText = String(text ?? '');
        _liveThinkTokenCount = _estimateThinkingTokens(_liveThinkLatestText);
        const target = _liveThinkInner;
        if (!target || !target.isConnected) return;
        const thinkBox = target.closest('.thinking-content');
        const nearBottom = !thinkBox || thinkBox.scrollHeight - thinkBox.clientHeight - thinkBox.scrollTop < 80;
        target.style.whiteSpace = 'pre-wrap';
        target.textContent = _liveThinkLatestText;
        // Keep the header label stable while reasoning. Never copy thinking
        // text into it: a late throttled commit could otherwise leak reasoning
        // into the "View thinking process" header after finalization.
        if (_liveThinkHeader && _liveThinkHeader.isConnected && isThinking) {
          _liveThinkHeader.textContent = 'Thinking\u2026';
        }
        if (thinkBox && nearBottom) thinkBox.scrollTop = thinkBox.scrollHeight;
        if (nearBottom) uiModule.scrollHistory();
      }

      function _ensureLiveThinkingThrottle() {
        if (!_liveThinkRenderThrottle) {
          _liveThinkRenderThrottle = createLiveThinkingThrottle(_commitLiveThinkingText, {
            prepare: ({ text, prepared }) => prepared ? String(text ?? '') : _liveThinkingText(text),
          });
        }
        return _liveThinkRenderThrottle;
      }

      function _stopLiveThinkTimer() {
        if (_liveThinkTimerId !== null) clearInterval(_liveThinkTimerId);
        _liveThinkTimerId = null;
      }

      function _startLiveThinkTimer() {
        if (_liveThinkTimerId !== null || !_liveThinkTimerEl) return;
        _liveThinkReducedMotion = !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
        const cadence = _liveThinkReducedMotion ? 1000 : 250;
        _liveThinkTimerId = setInterval(() => {
          if (!_liveThinkTimerEl || !_liveThinkTimerEl.isConnected) {
            _stopLiveThinkTimer();
            return;
          }
          const elapsed = (Date.now() - thinkingStartTime) / 1000;
          const seconds = elapsed.toFixed(_liveThinkReducedMotion ? 0 : 1);
          _liveThinkTimerEl.textContent = _formatThinkStats(seconds, _liveThinkTokenCount);
        }, cadence);
      }

      function _queueLiveThinking(text, prepared = false) {
        _ensureLiveThinkingThrottle().update({ text, prepared });
        _startLiveThinkTimer();
      }

      function _removeLiveThinkingSpinner() {
        const liveSpinner = _liveThinkSpinner;
        _liveThinkSpinner = null;
        if (liveSpinner) {
          const wrapper = liveSpinner.element;
          try { liveSpinner.destroy(); } catch (_) {}
          // createWhirlpool returns an outer wrapper around the Spinner's
          // inner element; destroy() removes only the inner element.
          wrapper?.remove?.();
        }
        if (_liveThinkSpinnerSlot) {
          _liveThinkSpinnerSlot.replaceChildren();
          _liveThinkSpinnerSlot = null;
        }
      }

      _flushLiveThinking = ({ text = null, rich = false } = {}) => {
        if (text !== null) _queueLiveThinking(text, true);
        if (_liveThinkRenderThrottle) _liveThinkRenderThrottle.flush();
        if (rich && _liveThinkInner && _liveThinkInner.isConnected) {
          _liveThinkInner.style.whiteSpace = '';
          _liveThinkInner.innerHTML = markdownModule.mdToHtml(_liveThinkLatestText);
        }
        return _liveThinkLatestText;
      };

      _cancelLiveThinkingWork = () => {
        if (_liveThinkRenderThrottle) _liveThinkRenderThrottle.cancel();
        _liveThinkRenderThrottle = null;
        _stopLiveThinkTimer();
        _cancelThinkingGrace();
        _removeLiveThinkingSpinner();
      };

      function _finalizeLiveThinking(text, rich = true) {
        const finalText = _flushLiveThinking({ text, rich });
        _cancelLiveThinkingWork();
        return finalText;
      }

      // Close the synthetic <think> we opened around vLLM reasoning deltas, so a
      // stream that ends mid-thinking doesn't persist an unclosed tag.
      // `currentAccumulated` is the FOREGROUND stop-state text — mirror the guard
      // the delta path uses (`if (!_isBg) currentAccumulated = accumulated`), or a
      // backgrounded stream overwrites the visible session's stop-state and
      // abortCurrentRequest/detachCurrentStream write it into the wrong bubble.
      _closeOpenThinkingMarkup = (isBackground) => {
        if (!_thinkOpen) return;
        accumulated += '</think>';
        roundText += '</think>';
        if (!isBackground) currentAccumulated = accumulated;
        _thinkOpen = false;
      };

      // Terminal finalize used by the catch path, which cannot see the
      // block-scoped helpers below.
      _endThinkingOnTerminalPath = ({ rich = true } = {}) => {
        if (isThinking) {
          isThinking = false;
          _thinkingMode = null;
          _thinkingRecheckAt = 0;
          _finalizeLiveThinking(_closedThinkingText(roundText), rich);
        } else {
          _cancelLiveThinkingWork();
        }
      };

      function _repinChatIfFollowing({ force = true } = {}) {
        if (uiModule.getAutoScroll && !uiModule.getAutoScroll()) return;
        try { uiModule.scrollHistory?.({ force }); } catch (_) {}
      }

      // Smoothly fold the live thinking drawer before a tool/answer replaces the round.
      function _collapseLiveThinkingSmooth(content = _liveThinkContent) {
        if (!content || !content.classList.contains('expanded')) return Promise.resolve();
        // The user's sticky choice is "open": leave the drawer as it is.
        if (window.__odysseusThinkingPrefOpen?.()) return Promise.resolve();
        const wasFollowing = !uiModule.getAutoScroll || uiModule.getAutoScroll();
        // The drawer shrink clamps scrollTop and fires a scroll event. Mark the
        // animation window so the chat scroll listener never mistakes it for
        // the user scrolling away from the bottom.
        uiModule.beginProgrammaticScroll?.(1000);
        const finishLayout = () => {
          uiModule.endProgrammaticScroll?.(400);
          if (wasFollowing) _repinChatIfFollowing({ force: true });
        };
        const toggle = content.closest('.thinking-section')?.querySelector('.thinking-toggle') || _liveThinkToggle;
        const reduce = !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
        if (reduce) {
          content.classList.remove('expanded');
          toggle?.classList.remove('expanded');
          finishLayout();
          return Promise.resolve();
        }
        return new Promise(resolve => {
          // Start from the drawer's rendered content height, not scrollHeight.
          // An expanded drawer is capped at 300px with internal scrolling, so
          // scrollHeight can be thousands of px; using it makes the drawer
          // snap open to full height for one frame before collapsing.
          const styles = getComputedStyle(content);
          const start = Math.max(0,
            content.getBoundingClientRect().height
            - (parseFloat(styles.paddingTop) || 0)
            - (parseFloat(styles.paddingBottom) || 0));
          content.style.maxHeight = start + 'px';
          content.style.overflow = 'hidden';
          content.style.transition = 'max-height 0.3s ease, padding 0.3s ease';
          void content.offsetHeight;
          content.classList.remove('expanded');
          if (toggle) toggle.classList.remove('expanded');
          content.style.maxHeight = '0px';
          content.style.paddingTop = '0px';
          content.style.paddingBottom = '0px';
          let done = false;
          const finish = () => {
            if (done) return;
            done = true;
            content.style.maxHeight = '';
            content.style.overflow = '';
            content.style.transition = '';
            content.style.paddingTop = '';
            content.style.paddingBottom = '';
            finishLayout();
            resolve();
          };
          content.addEventListener('transitionend', finish, { once: true });
          setTimeout(finish, 380);
        });
      }

      // Shared teardown for the terminal paths that end thinking without the
      // normal </think> transition (tool_start, agent_step, [DONE], errors).
      async function _endLiveThinkingSection({ rich = true } = {}) {
        isThinking = false;
        _thinkingMode = null;
        _thinkingRecheckAt = 0;
        const _closedLiveThinking = _closedThinkingText(roundText);
        const elapsed = thinkingStartTime ? ((Date.now() - thinkingStartTime) / 1000).toFixed(1) : null;
        _rememberTerminalThinking(_closedLiveThinking, elapsed);
        _finalizeLiveThinking(_closedLiveThinking, rich);
        if (_liveThinkHeader) _liveThinkHeader.textContent = (_liveThinkContent?.classList.contains('expanded') ? 'Hide' : 'View') + ' thinking process';
        if (_liveThinkTimerEl) _liveThinkTimerEl.textContent = elapsed ? _formatThinkStats(elapsed, _liveThinkTokenCount) : '';
        _removeLiveThinkingSpinner();
        await _collapseLiveThinkingSmooth(_liveThinkContent);
      }

      function _cancelThinkingGrace() {
        if (_thinkingGraceTimer !== null) clearTimeout(_thinkingGraceTimer);
        _thinkingGraceTimer = null;
        _thinkingRecheckAt = 0;
      }

      function _finishLiveThinkingTransition() {
        if (!isThinking) return;
        isThinking = false;
        _thinkingMode = null;
        _cancelThinkingGrace();
        const closedText = _closedThinkingText(roundText);
        const thinkTextLen = closedText.trim().length;
        _rememberTerminalThinking(closedText,
          thinkingStartTime ? ((Date.now() - thinkingStartTime) / 1000).toFixed(1) : null);
        _finalizeLiveThinking(closedText, thinkTextLen >= 20);

        // Models sometimes emit a trivial marker such as <think>The</think>.
        if (thinkTextLen < 20 && _liveThinkSection) {
          _liveThinkSection.remove();
          _liveThinkSection = null;
          _liveThinkContent = null;
          _liveThinkInner = null;
          _liveThinkHeader = null;
          _liveThinkSpinnerSlot = null;
          _liveThinkTimerEl = null;
          _liveThinkTokenCount = 0;
          _liveThinkToggle = null;
          _liveThinkDomId = null;
          _renderStream({ knownNormal: true, displayText: _roundDisplayProjector.current() });
          return;
        }

        const elapsed = thinkingStartTime ? ((Date.now() - thinkingStartTime) / 1000).toFixed(1) : null;
        if (elapsed) {
          accumulated = accumulated.replace(/<think>/i, '<think time="' + elapsed + '">');
          roundText = roundText.replace(/<think>/i, '<think time="' + elapsed + '">');
        }
        if (_liveThinkHeader) _liveThinkHeader.textContent = (_liveThinkContent?.classList.contains('expanded') ? 'Hide' : 'View') + ' thinking process';
        _removeLiveThinkingSpinner();
        if (_liveThinkTimerEl && elapsed) {
          _liveThinkTimerEl.textContent = _formatThinkStats(elapsed, _liveThinkTokenCount);
          _liveThinkTimerEl.style.marginLeft = 'auto';
          _liveThinkTimerEl.style.marginRight = '5px';
          const headerRow = _liveThinkTimerEl.closest('.thinking-header');
          if (headerRow) {
            if (_liveThinkToggle && _liveThinkToggle.parentElement === headerRow) headerRow.insertBefore(_liveThinkTimerEl, _liveThinkToggle);
            else headerRow.appendChild(_liveThinkTimerEl);
          }
        }

        const thinkingId = 'think-' + Date.now();
        const liveHeader = _liveThinkSection && _liveThinkSection.querySelector('.thinking-header');
        if (liveHeader) liveHeader.dataset.thinkingId = thinkingId;
        if (_liveThinkContent) _liveThinkContent.id = thinkingId;
        if (_liveThinkToggle) _liveThinkToggle.id = thinkingId + '-toggle';
        _collapseLiveThinkingSmooth(_liveThinkContent);

        const streamElement = _liveThinkSection ? _liveThinkSection.parentElement : roundHolder.querySelector('.stream-content');
        const replyHost = streamElement || roundHolder.querySelector('.body');
        if (replyHost && !replyHost.querySelector('.live-reply-content')) {
          const replyElement = document.createElement('div');
          replyElement.className = 'live-reply-content';
          replyHost.appendChild(replyElement);
        }
        _renderStream();
      }

      function _scheduleThinkingGrace() {
        if (_thinkingGraceTimer !== null || !_thinkingRecheckAt) return;
        const delay = Math.max(0, _thinkingRecheckAt - Date.now());
        _thinkingGraceTimer = setTimeout(() => {
          _thinkingGraceTimer = null;
          if (!isThinking || !roundHolder?.isConnected || abortCtrl?.signal?.aborted) return;
          _finishLiveThinkingTransition();
        }, delay);
      }

      // Terminal paths replace the whole round, so they should perform exactly
      // one rich markdown render instead of richly finalizing thinking, then
      // rendering the reply, then replacing both again.
      _finalizeRoundRender = () => {
        if (roundFinalized) return roundFinalization;
        const terminalHolder = roundHolder || holder;
        const dt = markdownModule.normalizeThinkingMarkup(_streamDisplayText(roundText));
        if (!dt.trim()) {
          terminalHolder.style.display = 'none';
          roundFinalized = true;
          roundFinalization = { rendered: true, holder: terminalHolder, hasContent: false };
          return roundFinalization;
        }
        const body = terminalHolder.querySelector('.body');
        const content = _ensureStreamLayout(body);
        content.style.minHeight = '';
        content.innerHTML = markdownModule.processWithThinking(markdownModule.squashOutsideCode(dt));
        if (window.hljs) terminalHolder.querySelectorAll('pre code').forEach((block) => window.hljs.highlightElement(block));
        roundFinalized = true;
        lastContentRoundHolder = terminalHolder;
        roundFinalization = { rendered: true, holder: terminalHolder, hasContent: true };
        return roundFinalization;
      };
      _finalizeInterruptedView = () => {
        _closeOpenThinkingMarkup(false);
        _endThinkingOnTerminalPath({ rich: false });
        const finalization = _finalizeRoundRender();
        return {
          rendered: !!finalization?.rendered,
          holder: finalization?.hasContent
            ? finalization.holder
            : (lastContentRoundHolder || finalization?.holder || roundHolder || holder),
          raw: accumulated,
        };
      };

      function _replyAfterClosedThinking(text) {
        text = markdownModule.normalizeThinkingMarkup(text || '');
        const closeRe = /<\/(?:think(?:ing)?|thought)>|<channel\|>/gi;
        let match = null;
        let last = null;
        while ((match = closeRe.exec(text || '')) !== null) last = match;
        if (!last) return '';
        return (text || '').slice(last.index + last[0].length).trimStart();
      }

      function _suppressThinkingForPersona() {
        return !!(roundHolder?._characterName || holder?._characterName);
      }

      function _visiblePersonaReplyText(text) {
        const normalized = markdownModule.normalizeThinkingMarkup(text || '');
        const extracted = markdownModule.extractThinkingBlocks(normalized);
        if (extracted && typeof extracted.content === 'string') return extracted.content.trimStart();
        return normalized;
      }

      function _isDirectEmailListingPrompt(text) {
        const q = String(text || '').toLowerCase();
        if (/\b(summarize|summarise|summary|tldr|recap|rundown|brief|how many|count|number of|total|urgent|important|priority|spam|junk|phishing|unsubscribe)\b/i.test(q)) {
          return false;
        }
        return /\b(show|list|display|view)\b.{0,50}\b(my\s+)?(inbox|emails?|mail|messages)\b/i.test(q)
          || /\b(what'?s|what is|what are|check)\b.{0,30}\b(my\s+)?(inbox|emails?|mail|messages)\b/i.test(q)
          || /\b(latest|newest|recent|last\s+\d+)\s+(emails?|messages|mail)\b/i.test(q)
          || /\b(emails?|messages|mail)\s+(from\s+)?(today|yesterday|last\s+week|last\s+month|last\s+year)\b/i.test(q);
      }

      function _isIntermediateEmailListDump(text) {
        const s = String(text || '').trim();
        return /^Here (?:are your emails|is your latest email)\b/i.test(s)
          || /^Latest emails? with attachments\b/i.test(s);
      }

      // Keep processing visible through whitespace/control-only deltas. Swap
      // it out only after replacement content is in the DOM, in the same paint.
      function _finishProcessingWhenVisible(content) {
        if (content && (content.textContent.trim() || content.querySelector('img, svg, canvas'))
            && spinner && spinner.element) spinner.destroy();
      }

      // Direct render helper for streaming text
      _renderStream = ({ knownNormal = false, displayText = null, replyText = null } = {}) => {
        if (
          sessionModule.getCurrentSessionId
          && sessionModule.getCurrentSessionId() !== streamSessionId
        ) return;
        if (!roundHolder || !roundHolder.isConnected) return;
        let dt = displayText === null
          ? (knownNormal
              ? _roundDisplayProjector.current()
              : markdownModule.normalizeThinkingMarkup(_streamDisplayText(roundText)))
          : String(displayText);
        const bodyEl = roundHolder.querySelector('.body');
        const contentEl = _ensureStreamLayout(bodyEl);
        if (_suppressThinkingForPersona()) {
          const visiblePersonaText = _visiblePersonaReplyText(dt);
          if (!visiblePersonaText.trim()) {
            contentEl.textContent = '';
            uiModule.scrollHistory();
            return;
          }
          const renderer = contentEl._streamRenderer ||
            (contentEl._streamRenderer = createStreamRenderer(contentEl, {
              render: (t) => markdownModule.mdToHtml(markdownModule.squashOutsideCode(t)),
              hljs: window.hljs,
            }));
          renderer.update(visiblePersonaText);
          _finishProcessingWhenVisible(contentEl);
          uiModule.scrollHistory();
          return;
        }

        // If thinking was already collapsed in-place, only render the reply portion
        let liveReply = contentEl.querySelector('.live-reply-content');
        if (liveReply) {
          // Extract reply text — handle native <think> tags and non-tag patterns
          let replyTrimmed = replyText === null ? '' : String(replyText);
          if (replyText === null) {
            const dt = markdownModule.normalizeThinkingMarkup(_streamDisplayText(roundText));
            const closedThinkReply = _replyAfterClosedThinking(dt);
            const { thinkingBlocks, content: extractedReply } = closedThinkReply
              ? { thinkingBlocks: [''], content: closedThinkReply }
              : markdownModule.extractThinkingBlocks(dt);
            if (thinkingBlocks.length) {
              replyTrimmed = (extractedReply || '').trim();
            } else {
            // Non-tag: check for garbled <think> (reasoning\n<think>reply)
            const _gm = dt.match(/^[\s\S]+?<(?:think(?:ing)?|thought)(?:\s+[^>]*)?>\s*([\s\S]*?)(?:<\/(?:think(?:ing)?|thought)>)?\s*$/i);
            if (_gm && _gm[1].trim()) {
              replyTrimmed = _gm[1].trim();
            } else {
              // Pure non-tag: find reply boundary
              const _rPrefixes = markdownModule.startsWithReasoningPrefix;
              const _rpStarts = ['Hey', 'Hi ', 'Hi!', 'Hello', 'Sure', 'Yes', 'No ', 'No,', 'Yo', 'OK', 'Here', 'Absolutely', 'Of course', 'Great', 'Alright', 'Thanks', 'Welcome', 'Good ', "I'm happy", "I'd be"];
              const _rt = (extractedReply || '').trimStart();
              if (_rPrefixes(_rt)) {
                const _rLines = _rt.split('\n');
                for (let _ri = 1; _ri < _rLines.length; _ri++) {
                  const _rl = _rLines[_ri].trim();
                  if (!_rl) continue;
                  if (_rpStarts.some(rp => _rl.startsWith(rp))) { replyTrimmed = _rLines.slice(_ri).join('\n'); break; }
                }
                if (!replyTrimmed) {
                  for (const rp of _rpStarts) {
                    const rx = new RegExp('[.!?]\\s*(' + rp.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + ')');
                    const m = rx.exec(_rt);
                    if (m && m.index > 20) { replyTrimmed = _rt.slice(m.index + 1).trim(); break; }
                  }
                }
              }
            }
            }
          }
          if (replyText === null) {
            roundReplyText = replyTrimmed;
            _replyDisplayProjector.reset();
            replyTrimmed = _replyDisplayProjector.append(replyTrimmed, roundReplyText);
          }
          if (replyTrimmed) {
            const r = liveReply._streamRenderer ||
              (liveReply._streamRenderer = createStreamRenderer(liveReply, {
                render: (t) => markdownModule.mdToHtml(markdownModule.squashOutsideCode(t)),
                hljs: window.hljs,
              }));
            r.update(replyTrimmed);
            _finishProcessingWhenVisible(liveReply);
          }
          // Reply empty or not — preserve thinking bar, don't fall through to full re-render
          uiModule.scrollHistory();
          return;
        }

        // Thinking compatibility normalization and display stripping are
        // intentionally omitted from the known-normal path. The incremental
        // projector already handled the newly appended boundary, so repeating
        // the full-round regex chains per delta would restore O(N^2) work.
        // If thinking is still streaming (unclosed <think>), show indicator instead of raw text
        if (!knownNormal && markdownModule.hasUnclosedThinkTag && markdownModule.hasUnclosedThinkTag(dt)) {
          const thinkStart = dt.search(/<(?:think(?:ing)?|thought)(?:\s+[^>]*)?>|<\|channel>thought/i);
          const thinkContent = dt.substring(Math.max(thinkStart, 0))
            .replace(/<(?:think(?:ing)?|thought)(?:\s+[^>]*)?>|<\|channel>thought\s*\n?/i, '')
            .replace(/<channel\|>/gi, '')
            .trim();
          const lines = thinkContent.split('\n').length;
          // Don't show beforeThink text during streaming — it'll appear in the final render
          // This prevents the "split into two" duplication
          contentEl.innerHTML =
            '<div class="thinking-section"><div class="thinking-header"><div class="thinking-header-left">Thinking' +
            (lines > 1 ? ` (${lines} lines)` : '') + '</div></div></div>';
          _finishProcessingWhenVisible(contentEl);
          // The stream renderer self-heals when it next sees this overwritten
          // container (streamingRenderer.js), so no explicit reset is needed here.
          uiModule.scrollHistory();
          return;
        }

        // Incremental streaming render: freeze finalized blocks, re-render only the
        // growing tail, and highlight each code block once on completion. This is
        // what keeps code-block hover buttons from flickering and avoids the O(N^2)
        // re-parse/re-highlight of the whole message on every token.
        // See streamingRenderer.js / streamingSegmenter.js.
        if (_docFenceOpened && !dt.trim()) {
          _showDocumentWritingStatus(contentEl);
          _finishProcessingWhenVisible(contentEl);
          uiModule.scrollHistory();
          return;
        }
        const renderer = contentEl._streamRenderer ||
          (contentEl._streamRenderer = createStreamRenderer(contentEl, {
            render: (t) => markdownModule.processWithThinking(markdownModule.squashOutsideCode(t)),
            hljs: window.hljs,
          }));
        renderer.update(dt);
        _finishProcessingWhenVisible(contentEl);
        uiModule.scrollHistory();
      };

      let _nextIsError = false;
      let _streamTerminalError = null;
      let _firstVisibleOutputSeen = false;
      const markFirstVisibleOutput = () => {
        if (_firstVisibleOutputSeen) return;
        _firstVisibleOutputSeen = true;
        _clientTtftSeconds = Number(((performance.now() - _ttftStartedAt) / 1000).toFixed(3));
        _stopTtftDisplay();
        clearFirstTokenWaitTimers();
      };

      streamReadLoop:
      while (true) {
        const { done, value } = await reader.read();
        _touchStreamActivity(streamSessionId);
        if (done) break;

        buffer += decoder.decode(value, { stream: true });
        const lines = buffer.split('\n');
        buffer = lines.pop() || '';

        for (const line of lines) {
          // Log SSE event types (e.g. "event: error") for debugging
          if (line.startsWith('event: ')) {
            const evtType = line.slice(7).trim();
            if (evtType === 'error') _nextIsError = true;
            continue;
          }
          if (line.startsWith('data: ')) {
            const data = line.slice(6);

            // (thinking spinner removal is handled in agent_step / tool_start / content handlers)

            // Background detection: are we on a different session?
            const _isBg = (sessionModule.getCurrentSessionId() !== streamSessionId);

            // On first transition to background, store state in map
            if (_isBg && !_backgroundStreams.has(streamSessionId)) {
              // Leave the block in its finished shape (rich, no pre-wrap) rather
              // than frozen as plain text — the user may navigate back to it.
              _flushLiveThinking({ rich: true });
              _cancelLiveThinkingWork();
              _backgroundStreams.set(streamSessionId, {
                status: 'running',
                accumulated: accumulated,
                sourcesHtml: _sourcesHtml,
                findingsData: null,
                abortCtrl,
                query: streamQuery,
                metrics: null,
              });
              if (sessionModule && sessionModule.markStreaming) {
                sessionModule.markStreaming(streamSessionId);
              }
              _syncForegroundStreamGlobals();
            }

            if (data === '[DONE]') {
              _streamSawDone = true;
              // DONE completes the protocol even if the HTTP connection stays
              // open for server cleanup. Do not wait for another network read.
              void reader.cancel().catch(() => {});
              _cancelThinkingTimer();
              _removeThinkingSpinner();
              const _completedStreamState = _activeStreams.get(streamSessionId);
              const _completedWhileAway = document.visibilityState !== 'visible' || !!_completedStreamState?.wasAway;
              _closeOpenThinkingMarkup(_isBg);
              // Always update background map if entry exists (even if user switched back)
              var bgDone = _backgroundStreams.get(streamSessionId);
              if (bgDone && !_isBg) {
                _backgroundStreams.delete(streamSessionId);
                _syncForegroundStreamGlobals();
              } else if (bgDone) {
                bgDone.status = 'completed';
                bgDone.accumulated = accumulated;
                if (_isBg) {
                  try {
                    _notifyStreamComplete(streamSessionId, streamQuery);
                    _insertStreamDoneToast(streamSessionId, streamQuery);
                  } catch (toastErr) {
                    console.warn('[bg-stream] Toast/notification error:', toastErr);
                  }
                }
                // CRITICAL: always mark stream complete for the sidebar dot
                try {
                  if (sessionModule && sessionModule.markStreamComplete) {
                    sessionModule.markStreamComplete(streamSessionId);
                  }
                } catch (dotErr) {
                  console.warn('[bg-stream] markStreamComplete error:', dotErr);
                }
                // Don't do foreground final render — the checkBackgroundStream poll
                // will detect 'completed' and reload history cleanly
                break streamReadLoop;
              }
              if (_completedWhileAway && sessionModule && sessionModule.markStreamComplete) {
                sessionModule.markStreamComplete(streamSessionId, { force: true });
                try {
                  _notifyStreamComplete(streamSessionId, streamQuery);
                } catch (notifyErr) {
                  console.warn('[stream] Away completion notification failed:', notifyErr);
                }
              }
              // Force-close thinking if still open (model never output boundary)
              if (isThinking) {
                isThinking = false;
                // The final round render below is authoritative and will render
                // the complete thinking + reply markup once.
                _finalizeLiveThinking(_closedThinkingText(roundText), false);
                var _elapsedDone = thinkingStartTime ? ((Date.now() - thinkingStartTime) / 1000).toFixed(1) : null;
                if (_elapsedDone) {
                  accumulated = accumulated.replace(/<think>/i, '<think time="' + _elapsedDone + '">');
                  roundText = roundText.replace(/<think>/i, '<think time="' + _elapsedDone + '">');
                }
                if (_liveThinkHeader) _liveThinkHeader.textContent = (_liveThinkContent?.classList.contains('expanded') ? 'Hide' : 'View') + ' thinking process';
                _removeLiveThinkingSpinner();
                if (_liveThinkTimerEl && _elapsedDone) {
                  _liveThinkTimerEl.textContent = _formatThinkStats(_elapsedDone, _liveThinkTokenCount);
                  _liveThinkTimerEl.style.marginLeft = 'auto';
                  _liveThinkTimerEl.style.marginRight = '5px';
                  var _hdrDone = _liveThinkTimerEl.closest('.thinking-header');
                  // Keep the chevron furthest right with the timer to its left
                  // (match the live + final-render layout) — insert before the
                  // toggle rather than appending (which would land after it).
                  if (_hdrDone) {
                    if (_liveThinkToggle && _liveThinkToggle.parentElement === _hdrDone)
                      _hdrDone.insertBefore(_liveThinkTimerEl, _liveThinkToggle);
                    else _hdrDone.appendChild(_liveThinkTimerEl);
                  }
                }
                // Assign stable IDs
                var _thinkIdDone = 'think-' + Date.now();
                var _liveHdrDone = _liveThinkSection && _liveThinkSection.querySelector('.thinking-header');
                if (_liveHdrDone) _liveHdrDone.dataset.thinkingId = _thinkIdDone;
                if (_liveThinkContent) _liveThinkContent.id = _thinkIdDone;
                if (_liveThinkToggle) _liveThinkToggle.id = _thinkIdDone + '-toggle';
              }
              // Normal foreground completion — metrics will be displayed in the final render block below
              break streamReadLoop;
            }
            try {
              const json = JSON.parse(data);
              if (['stable', 'complete', 'error', 'agent_terminal', 'chat_terminal'].includes(json.type)) {
                _cancelThinkingTimer();
                _removeThinkingSpinner();
                _settleTurnRendering();
              }
              if (
                (typeof json.delta === 'string' && json.delta.length > 0)
                || (json.type === 'final_response' && String(json.content || json.delta || '').length > 0)
              ) {
                markFirstVisibleOutput();
              }
              // Handle SSE error events (e.g. HTTP 404 from provider)
              if (_nextIsError || json.status >= 400) {
                _nextIsError = false;
                _streamTerminalError = createTerminalStreamError(json);
                console.error('Stream error:', _streamTerminalError.message);
                if (spinner && spinner.element) spinner.destroy();
                break;
              }
              if (json.delta || json.type === 'final_response' || json.type === 'agent_prep' || json.type === 'tool_approval_resolved' || json.type === 'generated_image' || json.type === 'tool_start' || json.type === 'tool_output' || json.type === 'tool_progress' || json.type === 'editor_progress' || json.type === 'agent_step' || json.type === 'loop_breaker_triggered' || json.type === 'intent_nudge_exhausted' || json.type === 'doc_stream_open' || json.type === 'doc_stream_delta' || json.type === 'research_progress') {
                clearResponseTimeout();
                clearProcessingProbe();
                clearFirstTokenWaitTimers();
              }
              if (json.type === 'generated_image') {
                _rememberGeneratedImage(json);
                if (!_isBg) _appendGeneratedImageBubble(json, streamSessionId);
                continue;
              }
              if (json.type === 'turn_mode') {
                if (!_isBg && _userMsgEl && chatRenderer.setUserModePill) {
                  chatRenderer.setUserModePill(_userMsgEl, json.mode || 'chat', !!json.auto_escalated);
                }
                continue;
              }
              if (json.type === 'agent_prep') {
                if (!_isBg) {
                  _cancelThinkingTimer();
                  // The existing processing row already owns this wait. Do
                  // not create a second status bubble beside it.
                  if (!spinner?.element) _replaceThinkingSpinner('Preparing agent');
                }
                continue;
              }
              if (json.type === 'tool_approval_resolved') {
                _cancelThinkingTimer();
                _removeThinkingSpinner();
                if (spinner && spinner.element) spinner.destroy();
                if (!_isBg && roundHolder && roundHolder !== holder) roundHolder.remove();
                if (!_isBg && holder) holder.remove();
                continue;
              }
              if (json.type === 'final_response') {
                _editorProgress = null;
                clearFinishEditorButton();
                try {
                  window.dispatchEvent(new CustomEvent('odysseus:agent-final-response', { detail: json }));
                } catch (_) {}
                const finalText = String(json.content || json.delta || '');
                if (!finalText.trim()) continue;
                if (!_isDirectEmailListingPrompt(msg) && _isIntermediateEmailListDump(finalText)) {
                  console.debug('[chat] suppressed intermediate email list final_response for non-list prompt');
                  continue;
                }
                if (!_turnRendering.accepts(json)) continue;
                _cancelThinkingTimer();
                _removeThinkingSpinner();
                _closeOpenThinkingMarkup(_isBg);
                const _finalRoundThinking = _closedThinkingText(roundText);
                if (_finalRoundThinking.trim()) {
                  _rememberTerminalThinking(_finalRoundThinking,
                    thinkingStartTime ? ((Date.now() - thinkingStartTime) / 1000).toFixed(1) : null);
                } else {
                  _terminalThinkingText = '';
                  _terminalThinkingElapsed = null;
                }
                if (isThinking) {
                  await _endLiveThinkingSection({ rich: false });
                } else {
                  _cancelLiveThinkingWork();
                }
                accumulated = finalText;
                if (!_isBg) currentAccumulated = accumulated;
                if (_isBg) {
                  var bgFinal = _backgroundStreams.get(streamSessionId);
                  if (bgFinal) bgFinal.accumulated = accumulated;
                  continue;
                }
                if (spinner && spinner.element) spinner.destroy();
                _ensureVisibleRoundForDelta();
                roundText = finalText;
                roundReplyText = null;
                roundFinalized = true;
                terminalFinalResponseRendered = true;
                roundFinalization = null;
                isThinking = false;
                _thinkingMode = null;
                _thinkingAnalysisGate.reset();
                _roundDisplayProjector.reset();
                _replyDisplayProjector.reset();
                const threadAbove = roundHolder?.previousElementSibling;
                if (threadAbove && threadAbove.classList.contains('agent-thread')) {
                  threadAbove.classList.add('has-bottom');
                }
                terminalFinalResponseRendered = _renderTerminalAnswer(finalText, '', json.render_owner, json.replacement_scope);
                if (json.photo_editor_action) renderPhotoEditorApplyButton(roundHolder, json.photo_editor_action);
                lastContentRoundHolder = roundHolder || lastContentRoundHolder;
                _repinChatIfFollowing({ force: true });
                continue;
              }
              if (json.delta) {
                if (!_turnRendering.accepts(json)) continue;
                if (!json.thinking && json.render_owner === 'streamed' && json.replacement_scope === 'turn') {
                  // The backend explicitly resumed synthesis after an
                  // intermediate structured answer. Start a fresh prose buffer.
                  accumulated = '';
                  roundText = '';
                  roundReplyText = null;
                  roundFinalized = false;
                  terminalFinalResponseRendered = false;
                  roundFinalization = null;
                  _roundDisplayProjector.reset();
                  _replyDisplayProjector.reset();
                  if (!_isBg) {
                    _ensureVisibleRoundForDelta();
                    _turnRendering.render({ body: roundHolder.querySelector('.body'), html: '', raw: '', render_owner: 'streamed', replacement_scope: 'turn' });
                  }
                }
                _cancelThinkingTimer();
                _removeThinkingSpinner();
                // Text arrived after tools — connect thread line to this bubble
                const _threadAbove = roundHolder?.previousElementSibling;
                if (_threadAbove && _threadAbove.classList.contains('agent-thread') && !_threadAbove.classList.contains('has-bottom')) {
                  _threadAbove.classList.add('has-bottom');
                }
                // VLLM reasoning tokens: wrap in <think> tags for the thinking UI.
                // Stateful open/close (not a whole-message substring check) so each round
                // of a multi-round agent response gets its own <think>…</think> — otherwise
	                // only round 1 is wrapped and rounds 2+ reasoning leaks into the answer.
	                let _delta = json.delta;
	                if (json.thinking && _suppressThinkingForPersona()) {
	                  continue;
	                }
	                if (json.thinking) {
	                  if (!_thinkOpen) { _delta = '<think>' + _delta; _thinkOpen = true; }
	                } else if (_thinkOpen) {
                  _delta = '</think>' + _delta; _thinkOpen = false;
	                }
	                const wasEmpty = !accumulated;
		                accumulated += _delta;
		                if (!_isBg) currentAccumulated = accumulated; // Foreground stop-state text
	                // First token arrived — switch stop button from processing to streaming
	                if (wasEmpty && submitBtn && !_isBg) {
	                  submitBtn.dataset.phase = 'receiving';
                }

                // Update background map if running in background
                if (_isBg) {
                  var bgEntry = _backgroundStreams.get(streamSessionId);
	                  if (bgEntry) bgEntry.accumulated = accumulated;
	                  continue; // Skip all DOM writes
	                }
	                _ensureVisibleRoundForDelta();
	                roundText += _delta;
	                _roundDisplayProjector.append(_delta, roundText);

                // Raw model text is not authorization to mutate the editor.
                // Detect document fences only for chat projection/status; the
                // server emits doc_stream_* after successful dispatch.
                if (!_docFenceOpened) {
                  _docFenceOpened = /```(?:create_document|documen(?:t)?)\s*\n/i.test(roundText);
                }

                // Detect thinking-in-progress:
                // 1. Normal: <think>...no closing tag yet
                // 2. Malformed: <think></think>\n...text but no second </think> yet
                // 3. Qwen3.5: "Thinking Process:" without <think> tags
                // Most deltas cannot change thinking state. Analyze cumulative
                // text only for a fresh tag/channel/reply boundary, an initial
                // reasoning prefix, or an expired false-close grace period.
                if (!_thinkingAnalysisGate.shouldAnalyze(roundText, {
                  isThinking,
                  nonTagThinking: _thinkingMode === 'prefix',
                  recheckAt: _thinkingRecheckAt,
                })) {
                  if (isThinking) {
                    _queueLiveThinking(roundText);
                  } else {
                    if (roundReplyText !== null) {
                      roundReplyText += _delta;
                      const replyDisplayText = _replyDisplayProjector.append(_delta, roundReplyText);
                      _renderStream({ replyText: replyDisplayText });
                    } else {
                      _renderStream({ knownNormal: true, displayText: _roundDisplayProjector.current() });
                    }
                    if (streamingTTS) window.aiTTSManager.streamingUpdate(roundText);
                  }
                  continue;
                }
                const normalizedRoundText = markdownModule.normalizeThinkingMarkup(roundText);
                let hasUnclosedThink = markdownModule.hasUnclosedThinkTag(normalizedRoundText);
                // Detect non-tag thinking patterns: "Thinking:", "Thinking Process:", Gemma-style reasoning
                // These patterns don't use <think> tags, so we simulate unclosed thinking during streaming
                const _replyPrefixes = ['Hey', 'Hi ', 'Hi!', 'Hello', 'Sure', 'Yes', 'No ', 'No,', 'Yo', 'OK', 'Here', 'Absolutely', 'Of course', 'Great', 'Alright', 'Thanks', 'Welcome', 'Good ', "I'm happy", "I'd be"];
                if (!hasUnclosedThink && !/<(?:think(?:ing)?|thought)(?:\s+[^>]*)?>|<\|channel>thought/i.test(normalizedRoundText)) {
                  const _trimmedRT = normalizedRoundText.trimStart();
                  const _isReasoning = markdownModule.startsWithReasoningPrefix(_trimmedRT);
                  if (_isReasoning) {
                    // Check if we can see a reply boundary yet (newline then reply pattern)
                    const _lines = _trimmedRT.split('\n');
                    let _replyFound = false;
                    for (let li = 1; li < _lines.length; li++) {
                      const _l = _lines[li].trim();
                      if (!_l) continue;
                      if (_replyPrefixes.some(rp => _l.startsWith(rp))) {
                        _replyFound = true;
                        break;
                      }
                    }
                    if (!_replyFound) {
                      // Also check within-line: "reasoning text.Reply text"
                      const _inlineReply = _replyPrefixes.some(rp => {
                        const rx = new RegExp('[.!?]\\s*' + rp.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'));
                        const m = rx.exec(_trimmedRT);
                        return m && m.index > 20;
                      });
                      if (!_inlineReply) hasUnclosedThink = true;
                    }
                  }
                }
                // Detect false close: <think>short</think> where real thinking follows untagged
                // Do NOT require a prior unclosed delta: providers can emit the
                // short open+close and leaked reasoning in one chunk.
                let _falseCloseDeadline = 0;
                if (!hasUnclosedThink) {
                  const _thinkMatch = normalizedRoundText.match(/<(?:think(?:ing)?|thought)(?:\s+[^>]*)?>([\s\S]*?)<\/(?:think(?:ing)?|thought)>/i);
                  const _thinkLen = _thinkMatch ? _thinkMatch[1].trim().length : 0;
                  if (_thinkMatch && _thinkLen < 20) {
                    const _afterClose = normalizedRoundText.replace(/<(?:think(?:ing)?|thought)(?:\s+[^>]*)?>([\s\S]*?)<\/(?:think(?:ing)?|thought)>/i, '').trim();
                    // Only keep waiting if there's trailing text that looks like thinking (not tool calls)
                    const _hasToolCall = /```(?:bash|python|web_search|read_file|write_file|create_document|edit_document|manage_|generate_image)/i.test(_afterClose);
                    const _hasOrphanClose = /<\/(?:think(?:ing)?|thought)>/i.test(_afterClose);
                    const _falseCloseStart = thinkingStartTime || Date.now();
                    if (_afterClose && !_hasToolCall && !_hasOrphanClose && (Date.now() - _falseCloseStart) < 500) {
                      hasUnclosedThink = true;
                      _falseCloseDeadline = _falseCloseStart + 500;
                      if (isThinking) {
                        _thinkingRecheckAt = _falseCloseDeadline;
                        _scheduleThinkingGrace();
                      }
                    } else if (isThinking) {
                      _cancelThinkingGrace();
                    }
                  }
                }

                if (hasUnclosedThink && !isThinking) {
                  isThinking = true;
                  _thinkingMode = /<(?:think(?:ing)?|thought)(?:\s+[^>]*)?>|<\|channel>thought/i.test(normalizedRoundText)
                    ? 'tag'
                    : 'prefix';
                  thinkingStartTime = Date.now();
                  _thinkingRecheckAt = _falseCloseDeadline || 0;
                  if (spinner && spinner.element) spinner.destroy();

                  // Create a live thinking box — starts folded: the header shows a
                  // one-line preview of the latest thought; click to read it all.
                  var thinkBody = roundHolder.querySelector('.body');
                  var thinkContent = _ensureStreamLayout(thinkBody);
                  thinkContent.style.minHeight = '';
                  _liveThinkDomId = 'live-think-' + Date.now() + '-' + Math.random().toString(36).slice(2, 8);
                  const _thinkOpenCls = window.__odysseusThinkingPrefOpen?.() ? ' expanded' : '';
                  thinkContent.innerHTML = `
                    <div class="thinking-section">
                      <div class="thinking-header" data-thinking-id="${_liveThinkDomId}">
                        <div class="thinking-header-left"><span class="live-think-header-text">Thinking\u2026</span></div>
                        <span class="live-think-spinner-slot" style="flex-shrink:0;margin-left:auto;"></span>
                        <span class="live-think-timer" style="font-size:11px;opacity:0.4;font-variant-numeric:tabular-nums;margin-left:6px;margin-right:5px;"></span>
                        <span class="thinking-toggle live-think-toggle${_thinkOpenCls}" id="${_liveThinkDomId}-toggle"></span>
                      </div>
                      <div class="thinking-content${_thinkOpenCls}" id="${_liveThinkDomId}">
                        <div class="thinking-content-inner live-think-inner"></div>
                      </div>
                    </div>`;
                  _liveThinkSection = thinkContent.querySelector('.thinking-section');
                  _liveThinkContent = thinkContent.querySelector('.thinking-content');
                  _liveThinkInner = thinkContent.querySelector('.live-think-inner');
                  _liveThinkHeader = thinkContent.querySelector('.live-think-header-text');
                  _liveThinkSpinnerSlot = thinkContent.querySelector('.live-think-spinner-slot');
                  _liveThinkTimerEl = thinkContent.querySelector('.live-think-timer');
                  _liveThinkToggle = thinkContent.querySelector('.live-think-toggle');
                  _liveThinkLatestText = '';
                  _cancelLiveThinkingWork();
                  _queueLiveThinking(roundText);
                  // Whirlpool spinner
                  if (_liveThinkSpinnerSlot) {
                    _liveThinkSpinner = spinnerModule.createWhirlpool(12);
                    _liveThinkSpinner.element.style.margin = '0';
                    _liveThinkSpinner.element.style.width = '12px';
                    _liveThinkSpinner.element.style.height = '12px';
                    _liveThinkSpinner.element.style.transform = 'translateY(-1px)'; // align the whirlpool with the header text
                    _liveThinkSpinnerSlot.appendChild(_liveThinkSpinner.element);
                  }
                  if (_thinkingRecheckAt) _scheduleThinkingGrace();
                } else if (hasUnclosedThink && isThinking) {
                  _queueLiveThinking(roundText);
                  continue;
                } else if (!hasUnclosedThink && isThinking) {
                  _finishLiveThinkingTransition();
                } else {
                  // Normal streaming: retain processing until the renderer has visible content.
                  if (roundReplyText !== null) {
                    roundReplyText += _delta;
                    const replyDisplayText = _replyDisplayProjector.append(_delta, roundReplyText);
                    _renderStream({ replyText: replyDisplayText });
                  } else {
                    _renderStream({ knownNormal: true, displayText: _roundDisplayProjector.current() });
                  }
                  // Feed streaming TTS with accumulated text
                  if (streamingTTS) window.aiTTSManager.streamingUpdate(roundText);
                }
              } else if (json.type === 'research_progress') {
                if (_isBg) continue; // Skip DOM updates in background
                _researchingStreamIds.add(streamSessionId);
                // Highlight research button while running
                var _rToggle = document.getElementById('research-toggle-btn');
                if (_rToggle) _rToggle.classList.add('research-running');
                // Request notification permission on first research event
                if ('Notification' in window && Notification.permission === 'default') {
                  Notification.requestPermission();
                }
                // Mark session as researching in sidebar
                var _rSid = sessionModule && sessionModule.getCurrentSessionId();
                if (_rSid && sessionModule.markResearching) sessionModule.markResearching(_rSid);
                const rp = json.data;
                // Start research timer + synapse on first progress event
                if (!_researchTimerEl && spinner && spinner.element) {
                  _researchStartTime = rp.started_at ? rp.started_at * 1000 : Date.now();
                  _researchAvgDuration = rp.avg_duration || null;
                  _researchTimerEl = document.createElement('div');
                  _researchTimerEl.className = 'research-timer';
                  // Styles in .research-timer CSS class
                  spinner.element.parentNode.insertBefore(_researchTimerEl, spinner.element.nextSibling);
                  _researchTimerInterval = setInterval(() => {
                    if (!_researchTimerEl) return;
                    var elapsed = Math.floor((Date.now() - _researchStartTime) / 1000);
                    var mm = String(Math.floor(elapsed / 60)).padStart(2, '0');
                    var ss = String(elapsed % 60).padStart(2, '0');
                    var txt = mm + ':' + ss;
                    if (_researchAvgDuration) {
                      var avgM = String(Math.floor(_researchAvgDuration / 60)).padStart(2, '0');
                      var avgS = String(Math.round(_researchAvgDuration % 60)).padStart(2, '0');
                      txt += ' / avg ' + avgM + ':' + avgS;
                    }
                    _researchTimerEl.textContent = txt;
                  }, 1000);
                  // Synapse visualization — insert right above the timer so
                  // it sits between the spinner message and the timer line.
                  try {
                    _researchSynapse = createResearchSynapse(spinner.element.parentNode, {
                      query: holder._researchQuery || rp.query || '',
                      startedAt: _researchStartTime,
                    });
                    // Move it to live between spinner and timer
                    if (_researchSynapse.element && _researchTimerEl) {
                      spinner.element.parentNode.insertBefore(_researchSynapse.element, _researchTimerEl);
                    }
                  } catch (e) { console.warn('synapse init failed', e); }
                }
                if (_researchSynapse) {
                  _researchSynapse.setPhase(rp.phase, rp);
                  if (typeof rp.round === 'number') _researchSynapse.setRound(rp.round);
                  if (typeof rp.total_sources === 'number') _researchSynapse.setSourceCount(rp.total_sources);
                  if (rp.phase === 'error') _researchSynapse.complete();
                }
                if (spinner && spinner.element) {
                  if (rp.phase === 'probing') {
                    spinner.updateMessage(`Verifying model: ${rp.model || '?'}`);
                  } else if (rp.phase === 'planning') {
                    spinner.updateMessage('Analyzing question & planning research strategy');
                  } else if (rp.phase === 'searching') {
                    const q = rp.queries ? `${rp.queries} queries` : '';
                    const s = rp.total_sources ? ` · ${rp.total_sources} sources` : '';
                    spinner.updateMessage(`Round ${rp.round || '?'}: Searching${q ? ' (' + q + ')' : ''}${s}`);
                  } else if (rp.phase === 'reading') {
                    spinner.updateMessage(rp.title ? `Reading: ${rp.title}` : `Round ${rp.round || '?'}: Reading ${rp.new_sources || ''} pages · ${rp.total_sources || 0} sources total`);
                  } else if (rp.phase === 'analyzing') {
                    spinner.updateMessage(`Round ${rp.round || '?'}: Analyzing ${rp.total_findings || 0} findings`);
                  } else if (rp.phase === 'writing') {
                    spinner.updateMessage(`Writing report · ${rp.total_sources || 0} sources`);
                  } else if (rp.phase === 'error') {
                    spinner.updateMessage(rp.message || 'Search error');
                  }
                }
              } else if (json.type === 'research_sources') {
                if (_isBg) {
                  // Store sources HTML in background map
                  if (json.data && json.data.length > 0) {
                    _sourcesHtml = _buildSourcesBox(json.data, 'research');
                    var bgE = _backgroundStreams.get(streamSessionId);
                    if (bgE) bgE.sourcesHtml = _sourcesHtml;
                  }
                  // Clear researching indicator for this background session
                  if (sessionModule && sessionModule.clearResearching) sessionModule.clearResearching(streamSessionId);
                  continue;
                }
                // Research done — clean up timer, show sources box, then spinner for LLM response
                _clearResearchTimer();
                holder._researchSources = json.data;
                var _rSid2 = sessionModule && sessionModule.getCurrentSessionId();
                if (_rSid2 && sessionModule.clearResearching) sessionModule.clearResearching(_rSid2);
                if (json.data && json.data.length > 0) {
                  _sourcesData = json.data; _sourcesType = 'research';
                  _sourcesHtml = _buildSourcesBox(json.data, 'research');
                }
                if (document.hidden) {
                  _notifyResearchComplete(_rSid2 || '', holder._researchQuery || '');
                }
              } else if (json.type === 'research_findings') {
                if (_isBg) {
                  var bgEf = _backgroundStreams.get(streamSessionId);
                  if (bgEf) bgEf.findingsData = json.data;
                  continue;
                }
                if (json.data && json.data.length > 0) {
                  _findingsData = json.data;
                }
              } else if (json.type === 'research_done') {
                // Research complete — reload session to show the persisted report
                _clearResearchTimer();
                if (sessionModule && sessionModule.clearResearching) {
                  sessionModule.clearResearching(streamSessionId);
                }
                _researchingStreamIds.delete(streamSessionId);
                // Small delay then reload session history which includes the full report
                setTimeout(async () => {
                  // Don't yank the user back to this chat if they've navigated
                  // away (e.g. started a new chat) while research finished —
                  // just refresh the sidebar so the report shows when they return.
                  if (sessionModule.getCurrentSessionId && sessionModule.getCurrentSessionId() === streamSessionId) {
                    await sessionModule.selectSession(streamSessionId);
                  } else {
                    await sessionModule.loadSessions();
                  }
                }, 500);
                continue;
              } else if (json.type === 'web_sources') {
                if (_isBg) {
                  if (json.data && json.data.length > 0) {
                    _sourcesHtml = _buildSourcesBox(json.data, 'web');
                    var bgE2 = _backgroundStreams.get(streamSessionId);
                    if (bgE2) bgE2.sourcesHtml = _sourcesHtml;
                  }
                  continue;
                }
                // Web search done — store sources for final render (don't render mid-stream)
                holder._webSources = json.data;
                if (json.data && json.data.length > 0) {
                  _sourcesData = json.data; _sourcesType = 'web';
                  _sourcesHtml = _buildSourcesBox(json.data, 'web');
                }
              } else if (json.type === 'followups') {
                if (_isBg) {
                  var bgF = _backgroundStreams.get(streamSessionId);
                  if (bgF) bgF.followups = json.data;
                  continue;
                }
                if (json.data && json.data.length > 0) _followupsData = json.data;
              } else if (json.type === 'images') {
                if (_isBg) {
                  var bgImgs = _backgroundStreams.get(streamSessionId);
                  if (bgImgs) bgImgs.images = json.data;
                  continue;
                }
                if (json.data && json.data.length > 0) _imagesData = json.data;
              } else if (json.type === 'workspace_rejected') {
                // Server refused to bind the posted workspace (deleted folder,
                // file path, sensitive dir, filesystem root). Clear the stored
                // value so the pill stops claiming a confinement that is not in
                // effect, and tell the user.
                const _wsPath = (json.data && json.data.path) || '';
                import('./workspace.js?v=20261231onename').then((m) => {
                  const ws = m.default || m;
                  if (ws && ws.setWorkspace) ws.setWorkspace('');
                });
                uiModule.showToast(
                  `Workspace ${_wsPath || '(unknown)'} is no longer usable; running without confinement`,
                  6000
                );
                continue;
              } else if (json.type === 'model_info') {
                // Update role label with model name as soon as we know it
                if (!_isBg && holder) {
                  const roleEl = holder.querySelector('.role');
                  if (roleEl) {
                    holder._requestedModel = json.requested_model || json.model || holder._requestedModel;
                    holder._actualModel = json.model || holder._actualModel || holder._requestedModel;
                    holder._requestedEndpointId = json.requested_endpoint_id || json.endpoint_id || holder._requestedEndpointId || null;
                    holder._requestedEndpointLabel = json.requested_endpoint_label || json.endpoint_label || holder._requestedEndpointLabel || 'Selected route';
                    holder._actualEndpointId = json.endpoint_id || holder._actualEndpointId || holder._requestedEndpointId;
                    holder._actualEndpointLabel = json.endpoint_label || holder._actualEndpointLabel || holder._requestedEndpointLabel;
                    if (json.suffix) holder._roleSuffix = json.suffix;
                    // Prepend character name if sent by server or set locally
                    var _charName = json.character_name || (presetsModule.getCharacterName ? presetsModule.getCharacterName() : '');
                    if (_charName) holder._characterName = _charName;
                    _setRoleModelLabel(roleEl, holder._requestedModel, holder._actualModel, {
                      suffix: holder._roleSuffix,
                      characterName: holder._characterName,
                      requestedEndpointId: holder._requestedEndpointId,
                      requestedEndpointLabel: holder._requestedEndpointLabel,
                      actualEndpointId: holder._actualEndpointId,
                      actualEndpointLabel: holder._actualEndpointLabel,
                    });
                  }
                }
              } else if (json.type === 'fallback') {
                // The selected model failed and another provider answered. Make
                // it visible so a misconfigured provider is never silently
                // masked under the selected model's name.
                if (!_isBg) {
                  var _selM = _shortModel(json.selected_model || '');
                  var _ansM = _shortModel(json.answered_by || '');
                  uiModule.showToast('Fallback: ' + _selM + ' failed — answered by ' + _ansM, 6000);
                  var _fallbackHolder = applyModelRouteEventState(json, holder, roundHolder, modelName);
                  if (_fallbackHolder) {
                    var _rEl = _fallbackHolder.querySelector('.role');
                    if (_rEl) {
                      var _tsS = _rEl.querySelector('.role-timestamp');
                      _rEl.textContent = _ansM + ' (fallback) ';
                      _rEl.title = (json.selected_model || '') + ' failed' +
                        (json.reason ? ': ' + json.reason : '') + ' — answered by ' + (json.answered_by || '');
                      _applyModelColor(_rEl, json.answered_by);
                      if (_tsS) _rEl.appendChild(_tsS);
                      _setRoleModelLabel(_rEl, _fallbackHolder._requestedModel, _fallbackHolder._actualModel, {
                        suffix: _fallbackHolder._roleSuffix,
                        characterName: _fallbackHolder._characterName,
                        reason: json.reason,
                        requestedEndpointId: _fallbackHolder._requestedEndpointId,
                        requestedEndpointLabel: _fallbackHolder._requestedEndpointLabel,
                        actualEndpointId: _fallbackHolder._actualEndpointId,
                        actualEndpointLabel: _fallbackHolder._actualEndpointLabel,
                      });
                    }
                  }
                }
              } else if (json.type === 'rounds_exhausted') {
                // The agent hit the per-turn step limit while still working.
                // Offer a Continue button instead of stalling silently.
                // NOTE: append to the chat-history container (bottom), NOT the
                // message body — the body innerHTML is re-rendered at stream
                // finalize, which would wipe a note placed inside it.
                const _chatBox = document.getElementById('chat-history');
                if (!_isBg && _chatBox) {
                  // Drop any prior box so repeated cap-hits each get a fresh
                  // Continue at the bottom (multiple continues in a row).
                  const _old = _chatBox.querySelector('.rounds-exhausted');
                  if (_old) _old.remove();
                  const note = document.createElement('div');
                  note.className = 'stopped-indicator rounds-exhausted';
                  const label = document.createElement('span');
                  label.className = 'rounds-exhausted-label';
                  label.textContent = `Reached the ${json.rounds || ''}-step limit — not finished.`;
                  note.appendChild(label);
                  const contBtn = document.createElement('button');
                  contBtn.className = 'continue-btn';
                  contBtn.title = 'Continue the task';
                  contBtn.textContent = 'Continue ▸';
                  const _holder = holder;
                  contBtn.addEventListener('click', () => {
                    note.remove();
                    _hideUserBubble = true;
                    _pendingContinue = _holder;
                    const msgInput = uiModule.el('message');
                    if (msgInput) {
                      msgInput.value = 'You hit the step limit before finishing — the task is not complete. Continue from exactly where you left off and keep going until it is done. Do NOT repeat work already done.';
                      const sb = document.querySelector('.send-btn');
                      if (sb) sb.click();
                    }
                  });
                  note.appendChild(contBtn);
                  _chatBox.appendChild(note);
                  if (uiModule.getAutoScroll?.() !== false) {
                    try { note.scrollIntoView({ block: 'end', behavior: 'smooth' }); } catch (_) { uiModule.scrollHistory && uiModule.scrollHistory(); }
                  }
                }
              } else if (json.type === 'model_actual') {
                if (!_isBg) {
                  var _modelHolder = applyModelRouteEventState(json, holder, roundHolder, modelName);
                  if (_modelHolder) _setRoleModelLabel(_modelHolder.querySelector('.role'), _modelHolder._requestedModel, _modelHolder._actualModel, {
                    suffix: _modelHolder._roleSuffix,
                    characterName: _modelHolder._characterName,
                    requestedEndpointId: _modelHolder._requestedEndpointId,
                    requestedEndpointLabel: _modelHolder._requestedEndpointLabel,
                    actualEndpointId: _modelHolder._actualEndpointId,
                    actualEndpointLabel: _modelHolder._actualEndpointLabel,
                  });
                }
              } else if (json.type === 'attachments') {
                if (_isBg) continue;
                // Update user bubble — replace file chips with image previews
                const _ub = document.querySelector('#chat-history .msg-user:last-of-type');
                if (_ub) {
                  const _aw = _ub.querySelector('.attach-cards');
                  if (_aw) {
                    for (const _att of json.data) {
                      const _isImg = (_att.mime || '').startsWith('image/') || /\.(png|jpg|jpeg|gif|webp|svg|bmp)$/i.test(_att.name || '');
                      if (_isImg && _att.id) {
                        // Skip if we already have a preview for this file id —
                        // on a regenerate the original user bubble keeps its
                        // photo and the backend re-emits the attachment event
                        // for the same id; without this guard we'd append a
                        // duplicate (which visually pushes the real photo off).
                        const _existingPreview = _aw.querySelector('[data-file-id="' + _att.id + '"]');
                        if (_existingPreview) {
                          if (_att.vision_model && !_existingPreview.querySelector('.attach-vision-model')) {
                            const _vl = document.createElement('div');
                            _vl.className = 'attach-vision-model';
                            _vl.textContent = 'Vision: ' + String(_att.vision_model).split('/').pop();
                            const _name = _existingPreview.querySelector('.attach-image-name');
                            if (_name) _existingPreview.insertBefore(_vl, _name);
                            else _existingPreview.appendChild(_vl);
                          }
                          continue;
                        }
                        const _card = window.CSS?.escape
                          ? _aw.querySelector(`.attach-card[data-name="${CSS.escape(String(_att.name || ''))}"]`)
                          : null;
                        const _iw = document.createElement('div');
                        _iw.className = 'attach-image-preview';
                        _iw.dataset.fileId = _att.id;
                        _iw.style.cursor = 'pointer';
                        _iw.onclick = () => window.open(API_BASE + '/api/upload/' + _att.id, '_blank');
                        const _im = document.createElement('img');
                        _im.src = API_BASE + '/api/upload/' + _att.id;
                        _im.alt = _att.name || 'Image';
                        _im.style.cssText = 'max-width:300px;max-height:200px;border-radius:6px;display:block;';
                        _iw.appendChild(_im);
                        if (_att.vision_model) {
                          const _vl = document.createElement('div');
                          _vl.className = 'attach-vision-model';
                          _vl.textContent = 'Vision: ' + String(_att.vision_model).split('/').pop();
                          _iw.appendChild(_vl);
                        }
                        if (_att.name) {
                          const _nm = document.createElement('div');
                          _nm.className = 'attach-image-name';
                          _nm.textContent = _att.name;
                          _iw.appendChild(_nm);
                        }
                        if (_card) _card.replaceWith(_iw); else _aw.appendChild(_iw);
                      } else {
                        const _card = window.CSS?.escape
                          ? _aw.querySelector(`.attach-card[data-name="${CSS.escape(String(_att.name || ''))}"]`)
                          : null;
                        if (_card && _att.id) {
                          _card.dataset.fileId = _att.id;
                          _card.style.cursor = 'pointer';
                          _card.onclick = () => window.open(API_BASE + '/api/upload/' + _att.id, '_blank');
                        }
                      }
                    }
                  }
                  // Caption / OCR text is no longer rendered as an inline
                  // collapsible on the user bubble — the user can view/edit
                  // it via the "Caption" button on the photo thumbnail.
                }
              } else if (json.type === 'rag_sources') {
                if (_isBg) continue;
                holder._ragSources = json.data;
              } else if (json.type === 'memories_used') {
                if (_isBg) continue;
                holder._memoriesUsed = json.data;
              } else if (json.type === 'compacted') {
                if (!_isBg) {
                  uiModule.showToast('Context compacted — older messages summarized');
                }
              } else if (json.type === 'context_trimmed') {
                if (!_isBg) {
                  const d = json.data || {};
                  const before = Number(d.messages_before || 0);
                  const after = Number(d.messages_after || 0);
                  const detail = before && after && before > after ? ` (${after}/${before} messages sent)` : '';
                  uiModule.showToast(`Context trimmed for this model${detail}`);
                }
              } else if (json.type === 'agent_terminal' || json.type === 'chat_terminal') {
                try {
                  window.dispatchEvent(new CustomEvent('odysseus:agent-terminal', { detail: json }));
                } catch (_) {}
                // The backend persisted canonical partial output, sanitized
                // failure metadata, and actual-route provenance before this
                // event. The terminal catch below reloads that exact record.
                _canonicalTerminalSaved = true;
                _terminalSavedStreams.add(streamSessionId);
                const priorMetrics = metrics;
                metrics = json.data || metrics;
                if (metrics && streamRunId) {
                  metrics._costRecordId = _metricsCostRecordId(streamRunId, json);
                }
                // Direct Chat may have emitted provider usage before its
                // terminal event. Carry that already-recorded state onto the
                // canonical terminal metadata instead of billing it twice.
                if (priorMetrics && priorMetrics._costRecorded && metrics) {
                  metrics._costRecorded = true;
                }
                if (_isBg) {
                  var bgTerminal = _backgroundStreams.get(streamSessionId);
                  if (bgTerminal) {
                    if (
                      bgTerminal.metrics
                      && bgTerminal.metrics._costRecorded
                      && metrics
                    ) {
                      metrics._costRecorded = true;
                    }
                    bgTerminal.metrics = metrics;
                    bgTerminal.status = 'completed';
                    if (metrics) {
                      chatRenderer.recordSessionMetricsCost(metrics, streamSessionId);
                    }
                  }
                  continue;
                }
                if (holder && metrics) {
                  applyModelMetricsState(metrics, holder, roundHolder, modelName);
                  const terminalMetricsTarget = _metricsTargetForTurn();
                  if (terminalMetricsTarget) displayMetrics(terminalMetricsTarget, metrics);
                }
              } else if (json.type === 'metrics') {
                metrics = json.data;
                if (metrics && _clientTtftSeconds != null) metrics.client_ttft = _clientTtftSeconds;
                if (metrics && streamRunId) {
                  metrics._costRecordId = _metricsCostRecordId(streamRunId, json);
                }
                if (!_isBg && holder && metrics) {
                  applyModelMetricsState(metrics, holder, roundHolder, modelName);
                }
                if (_isBg) {
                  var bgM = _backgroundStreams.get(streamSessionId);
                  if (bgM) {
                    bgM.metrics = json.data;
                    chatRenderer.recordSessionMetricsCost(bgM.metrics, streamSessionId);
                  }
                  continue;
                }
                if (metrics) {
                  const metricsTarget = _metricsTargetForTurn();
                  if (metricsTarget) displayMetrics(metricsTarget, metrics);
                  refreshChatContextHeader('metrics');
                }

              } else if (json.type === 'user_message_saved') {
                // The user bubble gets its DB id too, so regenerating or
                // editing it later cuts the chat by id, not page position.
                if (!_isBg && json.id) {
                  if (_userMsgEl) _userMsgEl.dataset.dbId = json.id;
                  else if (_regenKeptUserBubble) _regenKeptUserBubble.dataset.dbId = json.id;
                  _regenKeptUserBubble = null;
                }

              } else if (json.type === 'message_saved') {
                // Wire the persisted DB id onto the just-streamed bubble so it
                // can be edited/deleted immediately, without reloading the chat.
                if (_isBg) continue;
                if (json.id) _savedAssistantMessageId = String(json.id);
                if (holder && json.id) holder.dataset.dbId = json.id;

              } else if (json.type === 'tool_start') {
                _editorProgress = null;
                // A tool call is the model's first completed output for this
                // round, even though it is rendered as a structured card
                // rather than prose. Stop the initial TTFT ticker here so
                // browser/search execution time is not later mislabeled as
                // "waiting for first token" on the continuation bubble. The
                // running tool card owns elapsed time until tool_output.
                markFirstVisibleOutput();
                _closeOpenThinkingMarkup(_isBg);
                if (_isBg) continue;
                _cancelThinkingTimer();
                _removeThinkingSpinner();
                // Force-close thinking if still open — tools are real content, not thinking
                if (isThinking) {
                  await _endLiveThinkingSection({ rich: false });
                }
                // --- Finalize current text bubble (only once per round) ---
                if (spinner && spinner.element) spinner.destroy();
                _finalizeRoundRender();

                // Show the SearXNG results for this exact query immediately.
                // The agent's own web_search call may still be fetching pages;
                // this preview uses the fast metadata path so the user sees
                // results while the model is still synthesizing.
                const _toolNameLower = String(json.tool || '').toLowerCase();
                const _isSearchTool = _toolNameLower === 'web_search'
                  || _toolNameLower.endsWith('web_search')
                  || _toolNameLower.includes('__web_search');
                if (_isSearchTool && !_agentSearchPreviewShown) {
                  const _searchQuery = _webSearchQueryFromCommand(json.full_command || json.command || '');
                  if (_searchQuery) {
                    const _autoReady = _autoQuickLookupReply?.el?.isConnected
                      && _autoQuickLookupReply.el.dataset.quickLookupReady === 'true';
                    if (_autoReady) {
                      // The instant card already resolved. Keep it and skip
                      // the agent preview so the turn never shows two cards.
                      _agentSearchPreviewShown = true;
                      _autoQuickLookupReply = null;
                      _autoQuickLookupDone = null;
                      _autoQuickLookupController = null;
                    } else {
                      // Give the pending instant lookup a short chance to
                      // finish so the agent's preview can reuse it instead
                      // of issuing a second SearXNG query.
                      let _pendingResult = null;
                      if (_autoQuickLookupDone && _autoQuickLookupController
                          && !_autoQuickLookupController.signal.aborted) {
                        _pendingResult = await Promise.race([
                          _autoQuickLookupDone,
                          new Promise(resolve => setTimeout(() => resolve(null), 900)),
                        ]);
                      }
                      const _normSearch = v => String(v || '').toLowerCase().replace(/[^a-z0-9]+/g, ' ').trim();
                      const _pendingQuery = _normSearch(_pendingResult?.query);
                      const _agentQuery = _normSearch(_searchQuery);
                      const _sameQuery = !!_pendingQuery && !!_agentQuery
                        && (_pendingQuery === _agentQuery
                          || _pendingQuery.includes(_agentQuery)
                          || _agentQuery.includes(_pendingQuery));
                      const _reusePending = !!_pendingResult && _sameQuery
                        && _autoQuickLookupReply?.el?.isConnected;
                      if (_reusePending) {
                        _agentSearchPreviewShown = true;
                        _autoQuickLookupReply = null;
                      } else {
                        // Abort the stale lookup before starting the preview;
                        // otherwise both SearXNG requests race to the same box.
                        try { _autoQuickLookupController?.abort(); } catch (_) {}
                        _autoQuickLookupReply?.el?.remove();
                        _autoQuickLookupReply = null;
                        _agentSearchPreviewShown = true;
                        slashCommands.showInlineSearchPreview(_searchQuery, { expanded: false, persist: true }).catch(() => {});
                      }
                      _autoQuickLookupDone = null;
                      _autoQuickLookupController = null;
                    }
                  }
                }

                // Track tool name for contextual spinner labels
                _lastToolName = json.tool || '';

                // --- Thread timeline: group tools in a thread container ---
                const cmd = json.command || '';
                const chatBox = document.getElementById('chat-history');
                // Find existing thread to append to — check last few children
                // (agent_step may insert an empty msg-ai between tool rounds)
                let threadWrap = null;
                for (let ci = chatBox.children.length - 1; ci >= Math.max(0, chatBox.children.length - 5); ci--) {
                  const child = chatBox.children[ci];
                  if (child.classList.contains('agent-thread')) {
                    threadWrap = child;
                    break;
                  }
                  // Skip hidden (empty) bubbles and thinking spinners
                  if (child.style.display === 'none' || child.classList.contains('agent-thinking-dots')) continue;
                  // Stop if we hit a visible message bubble (has real content between tools)
                  if (child.classList.contains('msg')) break;
                }
                if (threadWrap) {
                  // Continuing an existing thread — remove has-bottom (agent_step may have set it
                  // expecting text, but we got more tools instead)
                  threadWrap.classList.remove('has-bottom');
                } else {
                  threadWrap = document.createElement('div');
                  threadWrap.className = 'agent-thread';
                  // Extend line up to connect to chat bubble above (if there is one)
                  const _prevSib = chatBox.lastElementChild;
                  const _hasBubbleAbove = _prevSib && (_prevSib.classList.contains('msg') && _prevSib.style.display !== 'none');
                  const _hasThreadAbove = _prevSib && _prevSib.classList.contains('agent-thread');
                  if (_hasBubbleAbove || _hasThreadAbove || (roundText.trim() && roundHolder && roundHolder.style.display !== 'none')) {
                    threadWrap.classList.add('has-top');
                  }
                  chatBox.appendChild(threadWrap);
                }
                threadWrap.classList.add('streaming');
                lastToolThread = threadWrap;
		                const toolInfo = _toolDisplayInfo(json.tool, cmd, json);
	                const toolLabel = toolInfo.label || _toolLabels[json.tool.toLowerCase()] || json.tool;
                const toolIcon = renderToolIcon(json.tool, cmd, json) || `<span class="agent-thread-icon">\u25B6</span>`;
	                const toolHeaderAction = toolInfo.headerActionHtml || '';
	                const node = document.createElement('div')
	                node.className = 'agent-thread-node running' + (_isPrivateBrowserTool(json.tool) ? ' open browser-preview-node' : '');
		                const cmdHtml = _isPrivateBrowserTool(json.tool) ? '' : (toolInfo.commandHtml || (cmd ? `<pre class="agent-thread-cmd">${esc(cmd)}</pre>` : ''));
                node.innerHTML = `<div class="agent-thread-dot"></div><div class="agent-thread-header">${toolIcon}<span class="agent-thread-tool">${esc(toolLabel)}</span>${toolHeaderAction}<span class="agent-thread-wave">▁▂▃</span></div><div class="agent-thread-content">${cmdHtml}</div>`;
                // Expand/collapse via delegated click handler (init at module bottom).
                threadWrap.appendChild(node);
                currentToolBubble = node;
                if (_isPrivateBrowserTool(json.tool)) {
                  _showPrivateBrowserPreview(json.command || '', node.querySelector('.agent-thread-content'));
                }
                // Animate the wave
                const waveEl = node.querySelector('.agent-thread-wave');
                if (waveEl) {
                  const waveFrames = ['▁▂▃', '▂▃▄', '▃▄▅', '▄▅▆', '▅▆▇', '▆▅▄', '▅▄▃', '▄▃▂'];
                  let waveIdx = 0;
                  node._waveInterval = setInterval(() => {
                    waveIdx = (waveIdx + 1) % waveFrames.length;
                    waveEl.textContent = waveFrames[waveIdx];
                  }, 100);
                }
                // Smooth per-second "cooking" timer — ticks every second (not
                // just on the 2s backend heartbeat) so a long-running tool
                // always shows visible motion and never reads as frozen.
                node._startTime = Date.now();
                node._elapsedTicker = setInterval(() => {
                  const hdr2 = node.querySelector('.agent-thread-header');
                  if (!hdr2) return;
                  let el2 = hdr2.querySelector('.agent-thread-elapsed');
                  if (!el2) {
                    el2 = document.createElement('span');
                    el2.className = 'agent-thread-elapsed';
                    // Sits on the LEFT, right after the icon.
                    const icon = hdr2.querySelector('.agent-thread-icon');
                    if (icon && icon.nextSibling) hdr2.insertBefore(el2, icon.nextSibling);
                    else hdr2.appendChild(el2);
                  }
                  const s = (Date.now() - node._startTime) / 1000;
                  // Hundredths so it visibly counts sub-second (1.00, 1.05, …).
                  el2.textContent = s < 60 ? `${s.toFixed(2)}s` : `${Math.floor(s / 60)}m ${(s % 60).toFixed(2).padStart(5, '0')}s`;
                }, 50);
                _repinChatIfFollowing({ force: true });

              } else if (json.type === 'editor_progress') {
                if (_isBg) continue;
                _editorProgress = json;
                if (spinner?.element) _startTtftDisplay();

              } else if (json.type === 'tool_progress') {
                // Long-running subprocess (bash, python) is still in
                // flight — refresh the running tool card with the
                // elapsed-time + tail of its stdout/stderr so the
                // user doesn't stare at a blind "Running…" spinner.
                if (_isBg) continue;
                if (!currentToolBubble) continue;
                const isImageProgress = /image/i.test(String(json.tool || '')) || /image/i.test(String(json.message || ''));
                if (!isImageProgress && (json.total || json.percent != null)) {
                  const content = currentToolBubble.querySelector('.agent-thread-content');
                  if (content) {
                    let progressEl = currentToolBubble.querySelector('.agent-image-progress');
	                    if (!progressEl) {
	                      progressEl = document.createElement('div');
	                      progressEl.className = 'agent-image-progress';
	                      progressEl.innerHTML = '<div class="agent-image-progress-row"><span class="agent-image-progress-label"></span><span class="agent-image-progress-value"></span></div>';
	                      content.appendChild(progressEl);
	                    }
                    const step = Number(json.step || 0);
                    const total = Number(json.total || 0);
                    const hasExactProgress = total > 0 || json.percent != null;
                    progressEl.classList.toggle('is-indeterminate', !hasExactProgress);
                    const pct = Number(json.percent != null ? json.percent : (total ? (step / total) * 100 : 0));
	                    const bounded = Math.max(0, Math.min(100, Number.isFinite(pct) ? pct : 0));
	                    const label = progressEl.querySelector('.agent-image-progress-label');
	                    const value = progressEl.querySelector('.agent-image-progress-value');
	                    if (label) label.textContent = json.message || 'Editing image…';
	                    if (value) value.textContent = hasExactProgress ? (total ? `${step}/${total}` : `${Math.round(bounded)}%`) : (json.elapsed ? `${json.elapsed}s` : '');
	                  }
	                }
                // The per-second ticker (started in tool_start) owns the
                // elapsed display; here we just surface the live output tail.
                const tailStr = (json.tail || '').trim();
                if (tailStr) {
                  let tailEl = currentToolBubble.querySelector('.agent-thread-tail');
                  if (!tailEl) {
                    tailEl = document.createElement('pre');
                    tailEl.className = 'agent-thread-tail';
                    tailEl.style.cssText = 'margin:4px 0 0;padding:6px 8px;font-size:11px;background:rgba(0,0,0,0.18);border-radius:4px;max-height:140px;overflow:auto;white-space:pre-wrap;opacity:0.85;';
                    const content = currentToolBubble.querySelector('.agent-thread-content');
                    if (content) content.appendChild(tailEl);
                  }
                  tailEl.textContent = tailStr;
                  tailEl.scrollTop = tailEl.scrollHeight;
                }
                uiModule.scrollHistory();

              } else if (json.type === 'tool_output') {
                // Let feature panels reconcile state from the actual tool
                // result rather than trying to infer completion from the
                // assistant's prose. Email unsubscribe uses this for the
                // exact UIDs deleted by an agent follow-up.
                try {
                  window.dispatchEvent(new CustomEvent('odysseus:agent-tool-output', { detail: json }));
                } catch (_) {}
                if (_isBg) continue;
                // --- Update the current thread node ---
                if (currentToolBubble) {
                  // Stop wave animation + the per-second cooking ticker
                  if (currentToolBubble._waveInterval) {
                    clearInterval(currentToolBubble._waveInterval);
                    currentToolBubble._waveInterval = null;
                  }
                  if (currentToolBubble._elapsedTicker) {
                    clearInterval(currentToolBubble._elapsedTicker);
                    currentToolBubble._elapsedTicker = null;
                  }
                  const ok = (json.exit_code === 0 || json.exit_code == null);
                  const cmd = json.command || '';
                  const guardBlocked = json.blocked === true && json.policy === 'external_untrusted_context';
                  if (guardBlocked) {
                    const now = Date.now();
                    if (!window._piGuardToastAt || now - window._piGuardToastAt > 8000) {
                      window._piGuardToastAt = now;
                      try { uiModule.showError('Prompt-injection guard blocked a tool. Turn it off in Settings → Tools → Agent.'); } catch (_) {}
                    }
                  }
                  let outHtml = '';
                  if (guardBlocked) {
                    outHtml = '<div style="margin:2px 0 6px;padding:6px 8px;border-left:3px solid var(--red);border-radius:4px;background:color-mix(in srgb, var(--red) 10%, transparent);font-size:11px;line-height:1.4;">Blocked by the <strong>prompt-injection guard</strong>. Turn it off in Settings → Tools → Agent → Prompt-injection guard, then retry.</div>';
                  }
                  if (!_suppressRawToolOutput(json.tool, ok) && json.output && json.output.trim()) {
                    outHtml += `<details class="agent-tool-output"><summary>Output</summary><pre>${esc(json.output)}</pre></details>`;
                  }
                  // File-write diff (write_file): show a before/after unified diff.
                  let diffHtml = '';
                  if (json.diff && json.diff.text) {
                    const d = json.diff;
                    // Collapsed summary: filename + +adds (green) / −dels (red).
                    const stat = [
                      d.new_file ? '<span class="diff-stat-new">new</span>' : '',
                      d.added ? `<span class="diff-stat-add">+${d.added}</span>` : '',
                      d.removed ? `<span class="diff-stat-del">−${d.removed}</span>` : '',
                    ].filter(Boolean).join(' ');
                    const rows = d.text.split('\n').map(line => {
                      let cls = 'diff-ctx', text = line;
                      if (line.startsWith('+++') || line.startsWith('---')) cls = 'diff-meta';
                      else if (line.startsWith('@@')) cls = 'diff-hunk';
                      // Drop the leading diff marker (+/-/space) — the row colour
                      // already encodes add/del, and keeping it doubles up with
                      // markdown "- " bullets (reads as "+-"/"--").
                      else if (line.startsWith('+')) { cls = 'diff-add'; text = line.slice(1); }
                      else if (line.startsWith('-')) { cls = 'diff-del'; text = line.slice(1); }
                      else if (line.startsWith(' ')) { text = line.slice(1); }
                      return `<span class="${cls}">${esc(text) || '&nbsp;'}</span>`;
                    }).join('');  // spans are display:block — a literal \n here would double-space the diff
                    diffHtml = `<details class="agent-tool-output agent-tool-diff"><summary><span class="diff-file">${esc(d.file || 'diff')}</span> <span class="diff-summary-stats">${stat}</span></summary><pre class="diff-pre">${rows}</pre></details>`;
                  }
                  // For file edits the "command" is the raw JSON args — redundant
                  // next to the diff, so hide it when we have a diff to show.
	                  const toolInfo2 = _toolDisplayInfo(json.tool, cmd, json);
		                  const browserTool = _isPrivateBrowserTool(json.tool) || (_isWebFetchTool(json.tool) && !!json.screenshot);
		                  const toolHeaderAction2 = toolInfo2.headerActionHtml || '';
                  const toolIcon2 = renderToolIcon(json.tool, cmd, json);
		                  const cmdHtml2 = browserTool ? '' : (toolInfo2.commandHtml || ((cmd && !(json.diff && json.diff.text)) ? `<pre class="agent-thread-cmd">${esc(cmd)}</pre>` : ''));
                  // Preserve the user's .open choice across the innerHTML
                  // rewrite \u2014 otherwise expanding a running tool collapses
                  // it as soon as the result lands, forcing the user to
                  // click again. Click handling is delegated (see init at
                  // bottom of file) so no per-node listener needed.
	                  if (browserTool) {
                    outHtml = _privateBrowserPreviewHtml(cmd, json.screenshot) + outHtml;
                  }
	                  const _wasOpen = currentToolBubble.classList.contains('open') || browserTool;
                  let _emailArgs = null;
                  try { _emailArgs = JSON.parse(cmd || '{}'); } catch (_) {}
                  const _emailAutoOpen = _emailSearchResults(_emailArgs || {}, json).length > 0;
                  currentToolBubble.className = 'agent-thread-node' + (ok ? '' : ' error') + (_wasOpen || _emailAutoOpen ? ' open' : '') + (browserTool ? ' browser-preview-node' : '');
                  currentToolBubble.innerHTML = `<div class="agent-thread-dot"></div><div class="agent-thread-header"><span class="agent-thread-icon">${ok ? '\u2713' : '\u2717'}</span>${toolIcon2}<span class="agent-thread-tool">${esc(toolInfo2.label || json.tool)}</span>${toolHeaderAction2}<span class="agent-thread-status">${ok ? 'done' : 'failed'}</span><span class="agent-thread-chevron" aria-hidden="true"></span></div><div class="agent-thread-content">${cmdHtml2}${outHtml}${diffHtml}</div>`;
                  // Reset so thinking spinner between tools says "Thinking" not the old tool's label
                  _lastToolName = '';
                  _repinChatIfFollowing({ force: true });
                }
                // --- Render generated images inline ---
                // Tools may carry the image URL either as a structured field
                // or as JSON inside `output` (older MCP/agent shapes). Saved
                // history already normalizes both via generatedImageResult;
                // use the same normalizer live so the image does not wait for
                // a refresh.
                const liveImage = generatedImageResult(json);
                if (liveImage) {
                  _rememberGeneratedImage(liveImage);
                  _appendGeneratedImageBubble(liveImage, streamSessionId);
                }
                // --- Render browser screenshots in tool output ---
                if (json.screenshot && currentToolBubble) {
                  const contentEl = currentToolBubble.querySelector('.agent-thread-content');
                  if (contentEl) {
                    _updatePrivateBrowserPreview(json, contentEl);
                    const screenshotSrc = chatRenderer.safeToolScreenshotSrc(json.screenshot);
                    const browserVisual = _isPrivateBrowserTool(json.tool) || (_isWebFetchTool(json.tool) && !!screenshotSrc);
                    if (screenshotSrc && !browserVisual) {
                      const details = document.createElement('details');
                      details.className = 'agent-tool-output';
                      const summary = document.createElement('summary');
                      summary.textContent = 'Screenshot';
                      const img = document.createElement('img');
                      img.src = screenshotSrc;
                      img.style.cssText = 'max-width:100%;border-radius:6px;margin-top:6px;border:1px solid var(--border)';
                      details.appendChild(summary);
                      details.appendChild(img);
                      contentEl.appendChild(details);
                    }
                  }
                }
                // --- Reload sessions after manage_session tool (delete, rename, etc.) ---
                // Debounce so bulk deletes don't fire loadSessions per call
                if (json.tool === 'manage_session' && sessionModule) {
                  if (window._manageSessionTimer) clearTimeout(window._manageSessionTimer);
                  window._manageSessionTimer = setTimeout(() => sessionModule.loadSessions(), 1000);
                }
                // --- Live-refresh the calendar after manage_calendar (add/edit/delete) ---
                // so a new event shows without the user hard-refreshing. Debounced
                // so a batch of event creates only triggers one refetch.
                if (json.tool === 'manage_calendar') {
                  if (window._manageCalTimer) clearTimeout(window._manageCalTimer);
                  window._manageCalTimer = setTimeout(
                    () => window.dispatchEvent(new CustomEvent('calendar-refresh')), 600);
                }
                // --- Live-refresh Memories after manage_memory changes ---
                if (json.tool === 'manage_memory') {
                  if (window._manageMemoryTimer) clearTimeout(window._manageMemoryTimer);
                  window._manageMemoryTimer = setTimeout(
                    () => window.dispatchEvent(new CustomEvent('memory-refresh')), 600);
                }
                // --- Apply UI control actions embedded in tool_output ---
                if (json.ui_event) {
                  chatStream.handleUIControl(json);
                }
                // Native document tool calls can arrive as a completed
                // tool_output without the text-fence streaming path. Open the
                // document editor from the real doc metadata carried on the
                // tool result so "create a document" never leaves only a chat
                // link behind if the later doc_update event is missed.
                if (
                  documentModule
                  && json.doc_id
                  && ['create_document', 'update_document', 'edit_document',
                      'draft_email', 'mcp__email__draft_email',
                      'draft_email_reply', 'mcp__email__draft_email_reply',
                      'ai_draft_email_reply', 'mcp__email__ai_draft_email_reply'].includes(json.tool)
                ) {
                  if (['draft_email', 'mcp__email__draft_email',
                       'draft_email_reply', 'mcp__email__draft_email_reply',
                       'ai_draft_email_reply', 'mcp__email__ai_draft_email_reply'].includes(json.tool)
                      && documentModule.loadDocument) {
                    documentModule.loadDocument(json.doc_id);
                  } else {
                    documentModule.handleDocUpdate({
                      type: 'doc_update',
                      doc_id: json.doc_id,
                      title: json.document_title || '',
                      language: json.document_language || '',
                      version: json.document_version || 1,
                      content: json.document_content || '',
                    });
                  }
                }

                // Schedule a thinking spinner between tool rounds (short delay so
                // agent_step in the same SSE chunk can cancel it before it shows)
                _scheduleToolWaitSpinner();
                uiModule.scrollHistory();

              } else if (json.type === 'doc_stream_open') {
                if (_isBg) {
                  // Store for replay when user returns to this session
                  var bgDocOpen = _backgroundStreams.get(streamSessionId);
                  if (bgDocOpen) {
                    bgDocOpen._docTitle = json.title || '';
                    bgDocOpen._docLang = json.language || '';
                    bgDocOpen._docContent = '';
                  }
                  continue;
                }
                if (documentModule) {
                  documentModule.streamDocOpen(json.title || '', json.language || '');
                }

              } else if (json.type === 'doc_stream_delta') {
                if (_isBg) {
                  var bgDocDelta = _backgroundStreams.get(streamSessionId);
                  if (bgDocDelta) bgDocDelta._docContent = json.content || '';
                  continue;
                }
                if (documentModule) {
                  documentModule.streamDocDelta(json.content || '');
                }

              } else if (json.type === 'doc_update') {
                // doc_update means the server already saved the doc to DB.
                if (_isBg) continue;
                _editorProgress = null;
                if (documentModule) {
                  documentModule.handleDocUpdate(json);
                }
                offerFinishEditorTurn();

              } else if (json.type === 'doc_suggestions') {
                if (_isBg) continue;
                _editorProgress = null;
                if (documentModule && documentModule.handleDocSuggestions) {
                  documentModule.handleDocSuggestions(json);
                }
                offerFinishEditorTurn();

              } else if (json.type === 'email_open') {
                if (_isBg) continue;
                import('./emailLibrary.js?v=20261205bubbleactions2').then(mod =>
                  mod.openEmailFromTool(json, () => sessionModule.getCurrentSessionId() === streamSessionId)
                ).catch(err => uiModule.showToast(`Could not open email: ${err.message}`));

              } else if (json.type === 'ui_control') {
                if (_isBg) continue;
                chatStream.handleUIControl(json.data || {});

              } else if (json.type === 'ask_user') {
                if (_isBg) continue;
                // The agent posed a multiple-choice question; the turn has ended.
                // Use the shared history renderer so the live and restored
                // versions have identical behavior.
                _cancelThinkingTimer();
                _removeThinkingSpinner();
                chatRenderer.renderAskUserCard(json.data || {});

              } else if (json.type === 'plan_update') {
                if (_isBg) continue;
                // Agent wrote back to the plan (ticked a step / revised). Update
                // the stored plan + live-refresh the docked plan window.
                const _pu = (json.data && json.data.plan) ? json.data.plan : '';
                if (_pu) _setStoredPlan(_pu);

              } else if (json.type === 'agent_step') {
                if (!_turnRendering.accepts(json)) continue;
                if (!startsContinuationRound(json)) {
                  // Keep the current label stable; the TTFT ticker owns it
                  // until visible output arrives.
                  continue;
                }
                _closeOpenThinkingMarkup(_isBg);
                if (_isBg) continue;
                _cancelThinkingTimer();
                _removeThinkingSpinner();
                if (isThinking) {
                  await _endLiveThinkingSection({ rich: false });
                } else {
                  _cancelLiveThinkingWork();
                }
                _finalizeRoundRender();
                // Mark thread as connected to bubble below
                const _activeThread = document.querySelector('.agent-thread.streaming');
                if (_activeThread) {
                  _activeThread.classList.add('has-bottom');
                }
                // --- New round: create fresh AI bubble with spinner ---
                currentToolBubble = null;
                roundFinalized = false;
                terminalFinalResponseRendered = false;
                roundFinalization = null;
                isThinking = false;
                roundReplyText = null;
                _thinkingMode = null;
                _thinkingRecheckAt = 0;
                _thinkingAnalysisGate.reset();
                _roundDisplayProjector.reset();
                _replyDisplayProjector.reset();
                _docFenceOpened = false;
                const box = document.getElementById('chat-history');
                const newWrap = document.createElement('div');
                newWrap.className = 'msg msg-ai msg-continuation streaming';
                // Add model name label
                const newRole = document.createElement('div');
                newRole.className = 'role';
                const metaS = sessionModule.getSessions().find(s => s.id === streamSessionId);
                inheritModelRouteState(holder, roundHolder, newWrap, metaS?.model || modelName);
                const _roundRequested = newWrap._requestedModel;
                const _roundActual = newWrap._actualModel;
                newRole.textContent = _modelRouteLabel(
                  _roundRequested,
                  _roundActual,
                  newWrap._requestedEndpointLabel,
                  newWrap._actualEndpointLabel,
                  newWrap._requestedEndpointId,
                  newWrap._actualEndpointId,
                ) || '';
                _applyModelColor(newRole, _roundActual);
                newWrap.appendChild(newRole);
                const newBody = document.createElement('div');
                newBody.className = 'body';
                newWrap.appendChild(newBody);
                box.appendChild(newWrap);
                roundHolder = newWrap;
                roundText = '';
                // Destroy any previous spinner before creating new one
                if (spinner && spinner.element) spinner.destroy();
                // Show spinner while waiting for text (skip for research — has its own progress)
                if (!_researchingStreamIds.has(streamSessionId)) {
                  spinner = spinnerModule.create('Generating response', 'right', 'wave');
                  newBody.appendChild(spinner.createElement());
                  spinner.start();
                }
                if (streamingTTS) window.aiTTSManager._streamSentencesSent = 0;
                _repinChatIfFollowing({ force: true });
              } else if (json.type === 'budget_exceeded') {
                if (_isBg) continue;
                _cancelThinkingTimer();
                _removeThinkingSpinner();
                const budgetDiv = document.createElement('div');
                budgetDiv.style.cssText = 'font-size:11px;opacity:0.6;font-style:italic;padding:4px 8px;margin:4px 0;';
                budgetDiv.textContent = `Tool budget reached (${json.used}/${json.limit} calls). Agent stopped.`;
                const chatBox = document.getElementById('chat-history');
                chatBox.appendChild(budgetDiv);

              } else if (json.type === 'loop_breaker_triggered' || json.type === 'intent_nudge_exhausted') {
                if (_isBg) continue;
                _cancelThinkingTimer();
                _removeThinkingSpinner();
                const guardDiv = document.createElement('div');
                guardDiv.className = 'stopped-indicator';
                const guardLabel = document.createElement('span');
                guardLabel.textContent = `[Agent guard: ${json.message || json.reason || 'internal stop'}]`;
                guardDiv.appendChild(guardLabel);
                const targetBody = roundHolder && roundHolder.querySelector('.body');
                if (targetBody) targetBody.appendChild(guardDiv);
                else {
                  const chatBox = document.getElementById('chat-history');
                  if (chatBox) chatBox.appendChild(guardDiv);
                }

              } else if (json.type === 'teacher_takeover') {
                if (!_turnRendering.accepts(json)) continue;
                if (_isBg) continue;
                _cancelThinkingTimer();
                _removeThinkingSpinner();
                // Finalize any in-flight bubble so the takeover banner
                // separates student attempt from teacher attempt.
                if (spinner && spinner.element) { try { spinner.destroy(); } catch(_){} spinner = null; }
                const chatBox = document.getElementById('chat-history');
                const banner = document.createElement('div');
                banner.className = 'teacher-takeover-banner';
                banner.style.cssText = 'margin:10px 0;padding:8px 12px;border-left:3px solid #c08a3e;background:rgba(192,138,62,0.08);font-size:12px;color:var(--fg);border-radius:4px;';
                const teacherName = json.teacher_model || 'teacher';
                const why = json.student_failure ? ` &mdash; <span style="opacity:0.7">${esc(json.student_failure)}</span>` : '';
                banner.innerHTML = `<strong>Teacher takeover:</strong> escalating to <code>${esc(teacherName)}</code>${why}`;
                chatBox.appendChild(banner);
                // Reset round bubble state so the teacher's first text starts a new bubble
                roundHolder = null;
                roundText = '';
                roundFinalized = false;
                terminalFinalResponseRendered = false;
                roundFinalization = null;
                currentToolBubble = null;
                uiModule.scrollHistory();

              } else if (json.type === 'skill_saved') {
                if (_isBg) continue;
                const chatBox = document.getElementById('chat-history');
                const note = document.createElement('div');
                note.className = 'skill-saved-note';
                note.style.cssText = 'margin:6px 0;padding:6px 10px;border-left:3px solid #4a8a4a;background:rgba(74,138,74,0.07);font-size:12px;color:var(--fg);border-radius:4px;';
                note.innerHTML = `<strong>Skill learned:</strong> <code>${esc(json.name || '')}</code>${json.category ? ` <span style="opacity:0.6">[${esc(json.category)}]</span>` : ''}`;
                chatBox.appendChild(note);
                uiModule.scrollHistory();

              } else if (json.type === 'escalation_failed' || json.type === 'skill_save_failed') {
                if (_isBg) continue;
                const chatBox = document.getElementById('chat-history');
                const note = document.createElement('div');
                note.className = 'escalation-failed-note';
                note.style.cssText = 'margin:6px 0;padding:6px 10px;border-left:3px solid #8a4a4a;background:rgba(138,74,74,0.07);font-size:12px;color:var(--fg);border-radius:4px;';
                const label = json.type === 'escalation_failed' ? 'Teacher could not solve it' : 'Skill not saved';
                note.innerHTML = `<strong>${label}:</strong> <span style="opacity:0.75">${esc(json.reason || '')}</span>`;
                chatBox.appendChild(note);
                uiModule.scrollHistory();

              } else if (json.error) {
                // --- Backend error (timeout, connection issue, etc.) ---
                console.error('Stream error from backend:', json.error);
                if (_isBg) continue;
                if (spinner && spinner.element) spinner.destroy();
                const errDiv = document.createElement('div');
                errDiv.style.cssText = 'color: var(--color-error); font-style: italic; padding: 4px 0;';
                errDiv.textContent = `[Error: ${json.error}]`;
                roundHolder.querySelector('.body').appendChild(errDiv);
                uiModule.scrollHistory();
              }
            } catch (e) {
              console.error('Error parsing SSE data:', e);
            }
          }
        }
      }

      if (_streamTerminalError) {
        throw _streamTerminalError;
      }
      if (!_streamSawDone) {
        if (!_canonicalTerminalSaved) {
          throw new Error('Stream closed before completion');
        }
        // The backend persisted a canonical terminal record (partial output +
        // failure metadata) before the connection died. Route through the
        // terminal-error path so that record is reloaded; falling through to
        // the success renderer would present the partial output as a clean
        // completion.
        throw createTerminalStreamError({
          text: 'Stream closed after canonical terminal event',
        });
      }

      // The final foreground render below is authoritative. Cancel any delayed
      // live-view work instead of parsing and rendering the full round once
      // here and then immediately replacing it.
      _cancelLiveThinkingWork();
      if (spinner && spinner.element) { try { spinner.destroy(); } catch (_) {} spinner = null; }
      _cancelThinkingTimer();
      _removeThinkingSpinner();
      // Stop any thread pulse animations
      document.querySelectorAll('.agent-thread.streaming').forEach(t => t.classList.remove('streaming'));
      // --- Final render (skip if stream was ever backgrounded or currently in background) ---
      const _isBgFinal = (sessionModule.getCurrentSessionId() !== streamSessionId) || _backgroundStreams.has(streamSessionId);
      if (!_isBgFinal) {
        if (!terminalFinalResponseRendered && !_turnRendering.isVisible(roundHolder.querySelector('.body'), _terminalAnswerHtml(roundText, roundHolder.querySelector('.body')))) _renderStream();
        if (spinner && spinner.element) { try { spinner.destroy(); } catch (_) {} spinner = null; }
        _cancelThinkingTimer();
        _removeThinkingSpinner();
        // Stop this visible thread's pulse animations.
        document.querySelectorAll('#chat-history .agent-thread.streaming').forEach(t => t.classList.remove('streaming'));
      }
      // Remove streaming class from all round bubbles
      holder.classList.remove('streaming');
      if (roundHolder && roundHolder !== holder) roundHolder.classList.remove('streaming');

      if (!_isBgFinal) {
        finalMeta = sessionModule.getSessions().find(s => s.id === sessionModule.getCurrentSessionId());
        const _finalModelHolder = applyModelMetricsState(
          metrics,
          holder,
          roundHolder,
          finalMeta?.model || modelName,
        ) || holder;
        const _finalActualModel = _finalModelHolder._actualModel || finalMeta?.model;
        const _finalRequestedModel = _finalModelHolder._requestedModel || finalMeta?.model || _finalActualModel;
        // Prepend character name if set
        var _charNameFinal = presetsModule.getCharacterName ? presetsModule.getCharacterName() : '';
        const roleEl = _finalModelHolder.querySelector('.role');
        if (roleEl) {
          _setRoleModelLabel(roleEl, _finalRequestedModel, _finalActualModel, {
            suffix: _finalModelHolder._roleSuffix,
            characterName: _charNameFinal || _finalModelHolder._characterName,
            requestedEndpointId: _finalModelHolder._requestedEndpointId,
            requestedEndpointLabel: _finalModelHolder._requestedEndpointLabel,
            actualEndpointId: _finalModelHolder._actualEndpointId,
            actualEndpointLabel: _finalModelHolder._actualEndpointLabel,
          });
        }
        holder.dataset.raw = accumulated;

        // Anti-stall: a turn that ran tools but ended with essentially no
        // final prose usually means the model stopped mid-task (the case
        // where you had to type "did you finish?"). Offer a one-click
        // Continue that resumes exactly where it left off — reuses the same
        // resume mechanism as the user-stop "[Message interrupted]" button.
        try {
          const _usedTools = holder.querySelector('.agent-thread-node');
          const _proseLen = String(accumulated || '').trim().length;
          if (_usedTools && _proseLen < 24 && !holder.querySelector('.agent-continue-btn')) {
            const _stall = document.createElement('div');
            _stall.className = 'stopped-indicator';
            const _lbl = document.createElement('span');
            _lbl.style.cssText = 'font-style:italic;opacity:0.7;';
            _lbl.textContent = 'Paused mid-task';
            _stall.appendChild(_lbl);
            const _cont = document.createElement('button');
            _cont.className = 'continue-btn resume-btn agent-continue-btn';
            _cont.title = 'Continue — pick up where it left off';
            _cont.innerHTML = '<span class="resume-btn-label">Resume</span><svg class="resume-btn-icon" width="16" height="16" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="m8 5 10 7-10 7z"></path></svg>';
            _cont.addEventListener('click', () => {
              _stall.remove();
              const mi = uiModule.el('message');
              if (mi) {
                mi.value = 'Continue — you stopped before finishing. Pick up exactly where you left off and complete the task.';
                const sb = document.querySelector('.send-btn');
                if (sb) sb.click();
              }
            });
            _stall.appendChild(_cont);
            (holder.querySelector('.body') || holder).appendChild(_stall);
          }
        } catch (_) {}

        const _terminalScrollSnapshot = uiModule.captureHistoryScroll?.();

        // Clear streaming minHeight lock
        const _streamContent = roundHolder.querySelector('.stream-content');
        if (_streamContent) _streamContent.style.minHeight = '';
        if (_docFenceOpened) {
          _finishDocumentWritingStatus(roundHolder, true);
          roundHolder.style.display = '';
        }

        // Finalize the last round's bubble — flatten stream-content wrapper for clean DOM
		        const finalDisplay = terminalFinalResponseRendered ? '' : _streamDisplayText(roundText, { final: _docFenceOpened });
	        if (terminalFinalResponseRendered) {
              // A canonical answer must not fall through to the empty-round
              // branch below, which hides continuation bubbles.
              _renderTerminalAnswer(roundText);
            } else if (finalDisplay.trim() && _turnRendering.isVisible(roundHolder.querySelector('.body'), _terminalAnswerHtml(finalDisplay, roundHolder.querySelector('.body')))) {
              // Preserve the actual streamed nodes, including selection.
            } else if (finalDisplay.trim()) {
	          var _body4 = roundHolder.querySelector('.body');
	          // Preserve sources expanded state before final render
	          var _wasExpanded = _sourcesExpanded || !!(_body4 && _body4.querySelector('.sources-content.expanded'));
	          if (_suppressThinkingForPersona()) {
	            const _personaFinal = _visiblePersonaReplyText(finalDisplay);
	            _body4.innerHTML = (_sourcesData ? _buildSourcesBox(_sourcesData, _sourcesType, _wasExpanded) : '')
	              + (_personaFinal.trim() ? linkifyEmailReferences(markdownModule.mdToHtml(markdownModule.squashOutsideCode(_personaFinal))) : '')
	              + (_findingsData ? chatRenderer.buildFindingsBox(_findingsData) : '');
	          } else {

	            // If thinking was collapsed in-place during streaming, preserve it
	            var _liveReplyEl = _body4 && _body4.querySelector('.live-reply-content');
	            var _extracted = _liveReplyEl ? markdownModule.extractThinkingBlocks(finalDisplay) : null;
	            var _finalReply = '';
	            if (_liveReplyEl) {
	              // Try standard extraction first (for native <think> tags)
	              if (_extracted?.thinkingBlocks?.length) {
	                _finalReply = (_extracted.content || '').trim();
	              } else {
	                // Non-tag thinking: extract reply from raw text
	                // Handle garbled thinking tag: "Thinking: reasoning\n<think>reply"
	                const _garbledMatch = finalDisplay.match(/^[\s\S]+?<(?:think(?:ing)?|thought)(?:\s+[^>]*)?>\s*([\s\S]*?)(?:<\/(?:think(?:ing)?|thought)>)?\s*$/i);
	                if (_garbledMatch && _garbledMatch[1].trim()) {
	                  _finalReply = _garbledMatch[1].trim();
	                } else {
	                  // Pure non-tag: find reply boundary by prefix patterns
	                  const _rs2 = ['Hey', 'Hi ', 'Hi!', 'Hello', 'Sure', 'Yes', 'No ', 'No,', 'Yo', 'OK', 'Here', 'Absolutely', 'Of course', 'Great', 'Alright', 'Thanks', 'Welcome', 'Good ', "I'm happy", "I'd be"];
	                  const _fr = (finalDisplay || '').trimStart();
	                  if (markdownModule.startsWithReasoningPrefix(_fr)) {
	                    const _fLines = _fr.split('\n');
	                    for (let _fi = 1; _fi < _fLines.length; _fi++) {
	                      const _fl = _fLines[_fi].trim();
	                      if (!_fl) continue;
	                      if (_rs2.some(rp => _fl.startsWith(rp))) { _finalReply = _fLines.slice(_fi).join('\n'); break; }
	                    }
	                    // Within-line check
	                    if (!_finalReply) {
	                      for (const rp of _rs2) {
	                        const rx = new RegExp('[.!?]\\s*(' + rp.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + ')');
	                        const m = rx.exec(_fr);
	                        if (m && m.index > 20) { _finalReply = _fr.slice(m.index + 1).trim(); break; }
	                      }
	                    }
	                  }
	                }
	              }
	            }
	            if (_liveReplyEl && _finalReply) {
	              // Render reply into the live-reply container (thinking bar already showing)
	              var _replyHtml = linkifyEmailReferences(markdownModule.mdToHtml(markdownModule.squashOutsideCode(_finalReply)));
	              _liveReplyEl.innerHTML = _replyHtml;
	              _liveReplyEl.classList.remove('live-reply-content');
	              if (_sourcesData) {
	                var _srcEl = document.createElement('div');
	                _srcEl.innerHTML = _buildSourcesBox(_sourcesData, _sourcesType, _wasExpanded);
	                _body4.insertBefore(_srcEl.firstChild || _srcEl, _body4.firstChild);
	              }
	              if (_findingsData) _body4.insertAdjacentHTML('beforeend', chatRenderer.buildFindingsBox(_findingsData));
	            } else {
	              // Full re-render (reply empty or no live-reply container)
	              _body4.innerHTML = (_sourcesData ? _buildSourcesBox(_sourcesData, _sourcesType, _wasExpanded) : '')
	                + linkifyEmailReferences(markdownModule.processWithThinking(markdownModule.squashOutsideCode(finalDisplay)))
	                + (_findingsData ? chatRenderer.buildFindingsBox(_findingsData) : '');
	            }
	          }
        } else if (_sourcesHtml) {
          var _body4b = roundHolder.querySelector('.body');
          var _wasExpanded2 = _sourcesExpanded || !!(_body4b && _body4b.querySelector('.sources-content.expanded'));
          _body4b.innerHTML = _sourcesData ? _buildSourcesBox(_sourcesData, _sourcesType, _wasExpanded2) : _sourcesHtml;
        } else if (roundHolder !== holder) {
          // Check if there's thinking content worth showing
          const _thinkingOnly = markdownModule.extractThinkingBlocks(_streamDisplayText(roundText));
          if (_thinkingOnly.thinkingBlocks?.length && !_thinkingOnly.content) {
            // Show thinking in a collapsed section even if no visible reply text
            const _body4c = roundHolder.querySelector('.body');
            if (_body4c) _body4c.innerHTML = markdownModule.processWithThinking(_streamDisplayText(roundText));
          } else {
            roundHolder.style.display = 'none';
            // Thread above expected a bubble below — remove has-bottom since bubble is hidden
            const _lastThread = roundHolder.previousElementSibling;
            if (_lastThread && _lastThread.classList.contains('agent-thread')) {
              _lastThread.classList.remove('has-bottom');
            }
          }
        }


        if (window.hljs) {
          roundHolder.querySelectorAll('pre code').forEach((block) => {
            window.hljs.highlightElement(block);
          });
        }
        if (markdownModule.renderMermaid) markdownModule.renderMermaid(roundHolder);

        // Render RAG sources if present
        if (holder._ragSources && holder._ragSources.length) {
          const details = document.createElement('details');
          details.className = 'rag-sources';
          const summary = document.createElement('summary');
          summary.textContent = `Sources (${holder._ragSources.length} documents)`;
          details.appendChild(summary);
          holder._ragSources.forEach(src => {
            const item = document.createElement('div');
            item.className = 'rag-source-item';
            const _esc = uiModule.esc;
            item.innerHTML = `<strong>${_esc(src.filename)}</strong> <span class="rag-similarity">${(src.similarity * 100).toFixed(1)}%</span><div class="rag-snippet">${_esc(src.snippet)}</div>`;
            details.appendChild(item);
          });
          holder.querySelector('.body').appendChild(details);
        }

        // Hide first bubble if it has no visible text content (e.g. agent went straight to tools)
        if (holder !== roundHolder && holder.style.display !== 'none') {
          const _hBody = holder.querySelector('.body');
          const _hText = _hBody ? _hBody.textContent.trim() : '';
          if (!_hText) holder.style.display = 'none';
        }

        // Attach footer to the last visible bubble (roundHolder for multi-round agent, holder for single)
        const footerTarget = (roundHolder && roundHolder !== holder && roundHolder.style.display !== 'none') ? roundHolder : holder;
        if (!footerTarget.querySelector('.msg-footer')) {
          footerTarget.appendChild(createMsgFooter(footerTarget, { animate: true }));
        }
        const _imagesBody = footerTarget.querySelector('.body');
        if (_imagesData && _imagesData.length && _imagesBody && !_imagesBody.querySelector('.chat-images')) {
          _imagesBody.insertAdjacentHTML('beforeend', chatRenderer.buildImageResults(_imagesData));
        }
        if (_followupsData && _followupsData.length && !footerTarget.querySelector('.followup-suggestions')) {
          footerTarget.insertAdjacentHTML('beforeend', chatRenderer.buildFollowups(_followupsData));
        }
        if (_generatedImagesForTurn.length && !_isBgFinal) {
          _generatedImagesForTurn.forEach(imgData => _appendGeneratedImageBubble(imgData, streamSessionId));
        }
        // Add "View Report" link for completed research
        if (_researchingStreamIds.has(streamSessionId)) {
          _appendViewReportLink(footerTarget, streamSessionId);
        }
        // Also store raw on the footer target so copy/TTS work
	        if (footerTarget !== holder) footerTarget.dataset.raw = accumulated;
		        try {
		          const _endToggles = Storage.loadToggleState();
		          if (_endToggles.plan_mode && accumulated) {
		            _setStoredPlan(accumulated);
		            _attachPlanActions(footerTarget, accumulated);
		          }
		        } catch (_) {}
	        if (addAITTSButton && accumulated && window.aiTTSManager?._provider !== 'disabled' && window.aiTTSManager?.available) {
	          addAITTSButton(footerTarget, accumulated);
	        }
        // TTS auto-play: streaming mode flushes remaining text, non-streaming enqueues full message
        if (accumulated && window.aiTTSManager && window.aiTTSManager.autoPlay) {
          const ttsBtn = holder.querySelector('.ai-tts-button');
          if (ttsBtn) {
            var ICON_PLAY_TTS = '<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor" stroke="none"><polygon points="6 3 20 12 6 21 6 3"/></svg>';
            var ICON_STOP_TTS = '<svg class="tts-wave" width="14" height="14" viewBox="0 0 24 24" fill="currentColor" stroke="none" aria-hidden="true"><rect class="tts-wave-bar" x="3" y="9" width="3" height="6" rx="1.5"/><rect class="tts-wave-bar" x="8" y="5" width="3" height="14" rx="1.5"/><rect class="tts-wave-bar" x="13" y="2" width="3" height="20" rx="1.5"/><rect class="tts-wave-bar" x="18" y="7" width="3" height="10" rx="1.5"/></svg>';
            const resetFn = () => {
              ttsBtn.innerHTML = ICON_PLAY_TTS;
              ttsBtn.classList.remove('playing', 'loading');
              ttsBtn.style.color = '#6b7280';
              ttsBtn.title = 'Read aloud';
            };
            if (streamingTTS) {
              // Flush remaining partial sentence and attach the real button
              window.aiTTSManager.streamingEnd(accumulated);
              window.aiTTSManager.streamingAttachButton(ttsBtn, resetFn);
              // If still playing sentences from the stream, show stop icon
              if (window.aiTTSManager.isPlaying || window.aiTTSManager._processing) {
                ttsBtn.innerHTML = ICON_STOP_TTS;
                ttsBtn.classList.add('playing');
                ttsBtn.style.color = 'var(--brand-color, var(--red))';
                ttsBtn.title = 'Stop';
              }
            } else {
              // Non-streaming fallback (autoPlay toggled mid-stream, etc.)
              window.aiTTSManager.enqueue(accumulated, ttsBtn, resetFn, footerTarget);
            }
          }
        }
        if (metrics) {
          displayMetrics(_metricsTargetForTurn() || footerTarget, metrics);
        }
        // Attach variant navigation if this was a regeneration
        _attachVariantNav(footerTarget);

        // Merge with previous stopped message if this was a continue
        if (_pendingContinue) {
          const prevEl = _pendingContinue;
          _pendingContinue = null;
          const prevBody = prevEl.querySelector('.body');
          const newBody = footerTarget.querySelector('.body');
          if (prevBody && newBody && prevEl.parentNode) {
            // Merge: combine raw text with *(continued)* marker
            const oldRaw = prevEl.dataset.raw || '';
            const newRaw = footerTarget.dataset.raw || '';
            const mergedRaw = oldRaw + '\n\n*(continued)*\n\n' + newRaw;
            prevEl.dataset.raw = mergedRaw;
            // Re-render merged content
            prevBody.innerHTML = markdownModule.processWithThinking(
              markdownModule.squashOutsideCode(mergedRaw)
            );
            // Remove the new bubble and re-add footer to the merged one
            footerTarget.remove();
            const oldFooter = prevEl.querySelector('.msg-footer');
            if (oldFooter) oldFooter.remove();
            prevEl.appendChild(createMsgFooter(prevEl));
            if (window.hljs) {
              prevEl.querySelectorAll('pre code').forEach(block => window.hljs.highlightElement(block));
            }

            // Persist merge to server
            const sid = sessionModule.getCurrentSessionId();
            if (sid) {
              fetch(`${API_BASE}/api/session/${sid}/merge-last-assistant`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ separator: '\n\n*(continued)*\n\n' })
              }).catch(e => console.warn('merge-last-assistant failed:', e));
            }
          }
        }
        // Reconcile only the final answer; the tool timeline retains its DOM.
        uiModule.restoreHistoryScroll?.(_terminalScrollSnapshot);
        _repinChatIfFollowing({ force: true });

        // A saved answer can correct the live answer without rebuilding the turn.
        if (!_pendingContinue) {
          const _needsCanonicalTurnRebuild = !!(
            lastToolThread
            || terminalFinalResponseRendered
            || _generatedImagesForTurn.length
          );
          if (_needsCanonicalTurnRebuild) {
            await _replaceLiveTurnWithSavedAssistantMessage();
          }
          if (_streamTurnMarker && _streamTurnMarker.parentNode) {
            _turnRendering.settle();
            _streamTurnMarker.remove();
          }
        }
      } // end if (!_isBgFinal)

    } catch (err) {
      // If a Stop or timeout was waiting for an identity header and the POST
      // failed before producing one, keep this on the cancellation path. There
      // is no safe headerless server cancel to send, but it must not be turned
      // into an automatic recovery attempt either. Only this send's own
      // queued Stop counts; a replacement's queued Stop is not ours to spend.
      const _pendingCatchKey = streamSessionId + ':' + streamGeneration;
      if (
        _pendingRunStops.has(_pendingCatchKey)
        && abortCtrl
        && !abortCtrl.signal.aborted
      ) {
        _pendingRunStops.delete(_pendingCatchKey);
        abortCtrl._reason = 'user-stop';
        abortCtrl.abort();
      }
      // Check if this stream was running in background — needed before any
      // stop-state write, so an errored background stream can't clobber the
      // foreground session's text.
      const _isBgCatch = (sessionModule.getCurrentSessionId() !== streamSessionId) || _backgroundStreams.has(streamSessionId);
      let _catchTerminalView = null;
      _closeOpenThinkingMarkup(_isBgCatch);
      if (_isBgCatch) {
        _cancelLiveThinkingWork();

        // A canonical terminal event may have been persisted immediately
        // before the stream moved into the background. Preserve that terminal
        // state instead of allowing the catch path to turn it back into a
        // running/error stream.
        const bgTerminal = _backgroundStreams.get(streamSessionId);
        if (bgTerminal && _terminalSavedStreams.has(streamSessionId)) {
          bgTerminal.status = 'completed';
          if (sessionModule && sessionModule.clearStreaming) {
            sessionModule.clearStreaming(streamSessionId);
          }
        }
      } else if (accumulated) {
        _catchTerminalView = _finalizeInterruptedView();
      } else {
        // Empty terminal views are owned by _renderCancelledBubble; do not run
        // the rich round renderer first because it hides an empty holder.
        _endThinkingOnTerminalPath({ rich: false });
      }
      const _catchViewHolder = _catchTerminalView?.holder || holder;

      if (_isBgCatch) {
        // Detaching intentionally closes only this browser subscriber. The
        // server-owned run is still live and will be rejoined on session entry.
        var bgErr = _backgroundStreams.get(streamSessionId);
        if (abortCtrl && abortCtrl._reason === 'detach') {
          if (bgErr && bgErr.status !== 'completed') bgErr.status = 'running';
        } else if (bgErr && (
          bgErr.status === 'completed' || _terminalSavedStreams.has(streamSessionId)
        )) {
          bgErr.status = 'completed';
          // [DONE] was already processed — this error is benign (e.g. reader.read() after close)
          // Don't override the completed status; just ensure the completed dot stays
          if (sessionModule && sessionModule.clearStreaming) {
            sessionModule.clearStreaming(streamSessionId);
          }
        } else if (bgErr) {
          console.error('Background stream error:', err);
          bgErr.status = 'error';
          if (sessionModule && sessionModule.clearStreaming) {
            sessionModule.clearStreaming(streamSessionId);
          }
        }
      }
      if (!_isBgCatch) {
        // Clean up any active spinner (e.g. "Generating response" during tool calls)
        if (spinner && spinner.element) spinner.destroy();
        _cancelThinkingTimer();
        _removeThinkingSpinner();
        document.querySelectorAll('#chat-history .agent-thread.streaming').forEach(t => t.classList.remove('streaming'));

        // Stop streaming TTS on any error/abort
        if (streamingTTS && window.aiTTSManager) window.aiTTSManager.stop();

        if (abortCtrl && abortCtrl.signal.aborted) {
          const abortReason = abortCtrl._reason || '';
          // Timeout-triggered aborts should remain visible instead of disappearing.
          if (timedOut || abortReason === 'timeout') {
            const timeoutMsg = _isAgent
              ? 'Agent response timed out. Try again, switch to a faster model, or reduce tool usage.'
              : 'Response timed out. Try again.';

            if (holder && !accumulated) {
              holder.querySelector('.body').innerHTML =
                `<div style="color: var(--color-error); font-style: italic; padding: 4px 0;">[${timeoutMsg}]</div>`;
            } else if (_catchViewHolder && accumulated) {
              const timeoutNote = document.createElement('div');
              timeoutNote.className = 'stopped-indicator';
              timeoutNote.innerHTML =
                `<span style="color: var(--color-error);">[${timeoutMsg}]</span>`;
              _catchViewHolder.querySelector('.body').appendChild(timeoutNote);
            }
            if (currentAbort === abortCtrl) currentAbort = null;
            return;
          }

          if (abortReason === 'offline') {
            const offlineMsg = 'Endpoint offline — switch model or try again.';
            if (holder && !accumulated) {
              holder.querySelector('.body').innerHTML =
                `<div style="color: var(--color-error); font-style: italic; padding: 4px 0;">[${offlineMsg}]</div>`;
            } else if (_catchViewHolder && accumulated) {
              const offlineNote = document.createElement('div');
              offlineNote.className = 'stopped-indicator';
              offlineNote.innerHTML =
                `<span style="color: var(--color-error);">[${offlineMsg}]</span>`;
              _catchViewHolder.querySelector('.body').appendChild(offlineNote);
            }
            if (currentAbort === abortCtrl) currentAbort = null;
            return;
          }

          if (abortReason === 'recovery') {
            const recoveryMsg = 'Streaming was interrupted after the tab went inactive. Partial output was preserved.';
            if (holder && !accumulated) {
              holder.querySelector('.body').innerHTML =
                `<div style="color: var(--color-error); font-style: italic; padding: 4px 0;">[${recoveryMsg}]</div>`;
            } else if (_catchViewHolder && accumulated) {
              const recoveryNote = document.createElement('div');
              recoveryNote.className = 'stopped-indicator';
              recoveryNote.innerHTML =
                `<span style="color: var(--color-error);">[${recoveryMsg}]</span>`;
              _catchViewHolder.querySelector('.body').appendChild(recoveryNote);
            }
            if (currentAbort === abortCtrl) currentAbort = null;
            return;
          }

          if (abortReason === 'stale-local') {
            const staleMsg = 'Stream connection ended. Composer unlocked; send again if needed.';
            if (holder && !accumulated) {
              holder.querySelector('.body').innerHTML =
                `<div style="opacity:0.7;font-style:italic;padding:4px 0;">[${staleMsg}]</div>`;
            } else if (_catchViewHolder && accumulated) {
              const staleNote = document.createElement('div');
              staleNote.className = 'stopped-indicator';
              staleNote.innerHTML = `<span style="opacity:0.7;">[${staleMsg}]</span>`;
              _catchViewHolder.querySelector('.body').appendChild(staleNote);
            }
            if (currentAbort === abortCtrl) currentAbort = null;
            return;
          }

          // User-initiated stop (or browser navigation abort).
          // Stopped before any text arrived — keep the bubble as a
          // "Cancelled by user" record (so it survives a refresh).
          if (holder && !accumulated) {
            _renderCancelledBubble(holder);
          }

          // Navigation and non-button aborts do not pass through the synchronous
          // Stop renderer. The catch render above owns markdown; add only the
          // interruption controls here so each terminal path renders once.
          if (_catchViewHolder && accumulated && currentHolder) {
            _catchViewHolder.dataset.raw = accumulated;
            const stoppedIndicator = document.createElement('div');
            stoppedIndicator.className = 'stopped-indicator';
            const stoppedLabel = document.createElement('span');
            stoppedLabel.textContent = '[Message interrupted]';
            stoppedIndicator.appendChild(stoppedLabel);
            const continueBtn = document.createElement('button');
            continueBtn.className = 'continue-btn resume-btn';
            continueBtn.title = 'Resume response';
            continueBtn.innerHTML = '<span class="resume-btn-label">Resume</span><svg class="resume-btn-icon" width="16" height="16" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="m8 5 10 7-10 7z"></path></svg>';
            continueBtn.addEventListener('click', () => {
              stoppedIndicator.remove();
              _hideUserBubble = true;
              _pendingContinue = _catchViewHolder;
              const msgInput = uiModule.el('message');
              if (msgInput) {
                msgInput.value = 'Continue from where you left off.';
                const sb = document.querySelector('.send-btn');
                if (sb) sb.click();
              }
            });
            stoppedIndicator.appendChild(continueBtn);
            _catchViewHolder.querySelector('.body').appendChild(stoppedIndicator);

            // Tell server to mark this message as stopped
            const _sid2 = sessionModule.getCurrentSessionId();
            if (_sid2) fetch(`${API_BASE}/api/session/${_sid2}/mark-stopped`, { method: 'POST' }).catch(e => console.warn('mark-stopped failed:', e));

            if (!_catchViewHolder.querySelector('.msg-footer')) {
              _catchViewHolder.appendChild(createMsgFooter(_catchViewHolder));
            }

            uiModule.scrollHistory();
          }

          // Now clear the abort controller
          if (currentAbort === abortCtrl) currentAbort = null;
        } else {
          console.error(err);
          // Stream died with a tool node still spinning. Its per-node tickers
          // (_elapsedTicker 50ms / _waveInterval 100ms) are normally cleared in
          // `tool_output`, which will never arrive now — without this sweep they
          // fire forever on the orphaned node (and auto-recover compounds it per
          // nudge). Safe here: auto-recover's new send is deferred 200ms, so no
          // fresh running nodes exist yet.
          document.querySelectorAll('.agent-thread-node.running').forEach(node => {
            if (node._waveInterval) { clearInterval(node._waveInterval); node._waveInterval = null; }
            if (node._elapsedTicker) { clearInterval(node._elapsedTicker); node._elapsedTicker = null; }
            node.classList.remove('running');
          });
          // Stream died unexpectedly — the "silently died" case. Re-engage the
          // model immediately (no wait) with a completion handshake, up to the
          // cap. Only auto-recover from connection-class failures; deterministic
          // errors (unsupported tools, 4xx/5xx, parse failures) surface right away
          // instead of burning the nudge budget on a guaranteed-to-fail retry.
          if (!(isRecoverableStreamError(err) && _tryAutoRecover(_catchViewHolder, accumulated, streamSessionId))) {
            if (err.terminalStreamError) {
              if (_canonicalTerminalSaved) {
                // Let this stream's finally block clear foreground state before
                // reselecting; otherwise selectSession would detach the already
                // terminal reader and leave a stale background-stream marker.
                setTimeout(async () => {
                  if (sessionModule.getCurrentSessionId() === streamSessionId) {
                    await sessionModule.selectSession(streamSessionId, { showLoading: false });
                  } else {
                    await sessionModule.loadSessions();
                  }
                }, 0);
              } else {
                // Streamed text is not evidence of a saved terminal record.
                // Reloading here erases partial replies when an upstream
                // failure left only the user message in server history.
                // Preserve the live answer and append the escaped error.
                const terminalBody =
                  _catchViewHolder?.querySelector('.body')
                  || roundHolder?.querySelector('.body')
                  || document.querySelector('.msg-ai:last-of-type .body');
                if (terminalBody) {
                  const terminalNote = document.createElement('div');
                  terminalNote.style.cssText = 'color: var(--color-error); font-style: italic; padding: 4px 0;';
                  terminalNote.textContent = `[Error: ${err.message}]`;
                  terminalBody.appendChild(terminalNote);
                }
              }
              return;
            }
            const errorHolder =
              _catchViewHolder?.querySelector('.body')
              || document.querySelector('.msg-ai:last-of-type .body');
            if (errorHolder) {
              let errMsg = `Error: ${err.message}`;
              // Add hint for tool-call errors
              if (err.message && (err.message.includes('tool') || err.message.includes('auto'))) {
                errMsg += '\n\nThis model may not support tools — try switching to Chat mode.';
              }
              typewriterInto(errorHolder, errMsg);
            }
          }
        }
      }
    } finally {
      _editorProgress = null;
      document.querySelectorAll('.agent-finish-editor').forEach(button => button.remove());
      _settleTurnRendering();
      _cancelLiveThinkingWork();
      clearResponseTimeout();
      clearProcessingProbe();
      clearFirstTokenWaitTimers();
      _stopTtftDisplay();
      // A replacement send bumps the session's generation the moment it
      // starts, before it registers or reaches the server, so cleanup rights
      // are decided by generation: a superseded send may remove only what it
      // itself owns (its stream registration by controller identity, its own
      // generation's queued Stop) and must leave session-level state — the
      // reader session id, research marker, UI — to the replacement.
      const _ownsStreamState =
        _streamGenerations.get(streamSessionId) === streamGeneration;
      if (_ownsStreamState && sessionModule.getCurrentSessionId() === streamSessionId) {
        documentModule?.streamDocFinalize?.();
      }
      if (_ownsStreamState && _streamSawDone) {
        sessionModule.markStreamComplete?.(streamSessionId);
      } else if (_ownsStreamState && abortCtrl?._reason === 'user-stop') {
        sessionModule.clearStreaming?.(streamSessionId);
      }
      const _finallyRegistered = _activeStreams.get(streamSessionId);
      if (!_finallyRegistered || _finallyRegistered.abortCtrl === abortCtrl) {
        _activeStreams.delete(streamSessionId);
      }
      _pendingRunStops.delete(streamSessionId + ':' + streamGeneration);
      if (_ownsStreamState) {
        if (_streamSessionId === streamSessionId) _streamSessionId = null;
        if (_sendStates.get(streamSessionId) === _sendState) {
          _sendStates.delete(streamSessionId);
        }
        // Superseded sends must not resync: with the replacement not yet
        // registered, a stale sync would set isStreaming false and drop
        // currentAbort while _sendInFlight is already false, reopening the
        // send gate mid-preflight. The replacement syncs when it registers
        // or finishes.
        _syncForegroundStreamGlobals();
      }
      // Streaming done — let screen readers announce the settled response.
      if (_ownsStreamState) {
        const _chatLogDone = document.getElementById('chat-history');
        if (_chatLogDone) _chatLogDone.setAttribute('aria-busy', 'false');
      }
      // Research markers gate /api/research/cancel in the Stop handler, so a
      // superseded send must not strip a replacement research run's marker.
      if (_ownsStreamState) _researchingStreamIds.delete(streamSessionId);
      if (_researchingStreamIds.size === 0) {
        var _rToggleCleanup = document.getElementById('research-toggle-btn');
        if (_rToggleCleanup) _rToggleCleanup.classList.remove('research-running');
      }

      // Only reset UI state if still on the stream's session, never
      // backgrounded, and no replacement stream owns the session now — the
      // replacement disabled the composer for its own send, so re-enabling
      // it here would hand input back mid-stream.
      const _isBgFinally = (sessionModule.getCurrentSessionId() !== streamSessionId) || _backgroundStreams.has(streamSessionId);
      if (_ownsStreamState) _terminalSavedStreams.delete(streamSessionId);

      if (!_isBgFinally && _ownsStreamState) {
        // Reset button to idle state
        updateSubmitButton('idle', submitBtn);

        // Re-enable message input; on mobile blur to dismiss keyboard
        if (messageInput) {
          messageInput.disabled = false;
          if (window.innerWidth <= 768) {
            messageInput.blur();
          } else if (!document.getElementById('doc-editor-pane')) {
            // Do not steal focus from an open document at stream completion.
            // preventScroll also keeps the chat viewport stable in browsers
            // that reveal a focused input even when it is already visible.
            try { messageInput.focus({ preventScroll: true }); }
            catch (_) { messageInput.focus(); }
          }
        }

        // Clear tracking variables
        currentAccumulated = '';
        currentHolder = null;
        currentSpinner = null;
        _researchingStreamIds.delete(streamSessionId);
        // Clear research-running highlight if no more active research
        if (_researchingStreamIds.size === 0) {
          var _rToggle2 = document.getElementById('research-toggle-btn');
          if (_rToggle2) _rToggle2.classList.remove('research-running');
        }
        _clearResearchTimer();

        // Re-enable research button and auto-untoggle after use
        // (skip if clarification round — keep toggle on for follow-up)
        const _el = uiModule.el;
        const _researchBtn = _el('research-toggle-btn');
        const _researchToggle = _el('research-toggle');
        if (_researchToggle && _researchToggle.checked) {
          _researchToggle.checked = false;
          Storage.setToggle('research', false);
        }
        if (_researchBtn) {
          _researchBtn.disabled = false;
          _researchBtn.classList.remove('active');
          _researchBtn.style.display = 'none';
        }
        // Also sync overflow and tool sidebar buttons
        const _overflowRes = _el('overflow-research-btn');
        if (_overflowRes) _overflowRes.classList.remove('active');
        const _toolRes = _el('tool-research-btn');
        if (_toolRes) _toolRes.classList.remove('active');

      }

      // Research clarification timeout — if user doesn't reply within 5 min, show timeout
      if (holder && holder._roleSuffix === 'Research' && !_researchingStreamIds.has(streamSessionId)) {
        var _timeoutSessionId = streamSessionId;
        var _timeoutTimer = setTimeout(async function() {
          // Check if research_pending is still active (user hasn't replied)
          try {
            var _box = document.getElementById('chat-history');
            if (_box && sessionModule.getCurrentSessionId() === _timeoutSessionId) {
              var _timeoutMsg = document.createElement('div');
              _timeoutMsg.className = 'msg msg-ai';
              _timeoutMsg.innerHTML = '<div class="role">Odysseus</div><div class="body" style="opacity:0.6;font-style:italic;">Research clarification timed out. Toggle research again to start over.</div>';
              _box.appendChild(_timeoutMsg);
              uiModule.scrollHistory();
            }
          } catch(_te) {}
        }, 5 * 60 * 1000);
        // Cancel timeout if user sends a message
        var _origSubmit = window._researchTimeoutTimer;
        if (_origSubmit) clearTimeout(_origSubmit);
        window._researchTimeoutTimer = _timeoutTimer;
      }

      // Release Web Lock
      if (_webLockRelease) {
        _webLockRelease();
        _webLockRelease = null;
      }

      // Refresh session list after a delay (picks up auto-generated names)
      setTimeout(() => {
        if (sessionModule && sessionModule.loadSessions) {
          sessionModule.loadSessions();
        }
      }, 3000);
      _drainQueuedAgentRequests();
    }
  }

  /**
   * Abort current chat request
   */
  // stopServer=true ONLY for an explicit user Stop. The run is now DETACHED
  // (survives tab close / navigation), so the generic abort used by cleanup
  // paths (session switch, delete, reader teardown on tab close) must NOT stop
  // the server run — otherwise closing the tab would kill the background task,
  // defeating the whole point. Only the Stop button cancels the server run.
  export function abortCurrentRequest(stopServer = false) {
    const _sid = (sessionModule && sessionModule.getCurrentSessionId && sessionModule.getCurrentSessionId())
      || _streamSessionId
      || (window.sessionModule && window.sessionModule.getCurrentSessionId && window.sessionModule.getCurrentSessionId());
    // The CURRENT send's controller comes from its send state, installed at
    // send commit — never borrowed from the stream registry, which during the
    // replacement's preflight still holds the superseded send's entry.
    // Aborting that older controller here would sever the only identity
    // channel able to name the old run. A send committed but pre-POST has a
    // null controller: the Stop queues and there is nothing to abort yet.
    const _sendStateNow = _sid ? _sendStates.get(_sid) : null;
    const active = _getForegroundStreamState();
    const abortCtrl = _sendStateNow
      ? _sendStateNow.abortCtrl
      : (active ? active.abortCtrl : currentAbort);
    let abortNow = true;
    if (stopServer) {
      try {
        if (_sid) {
          // Before response headers arrive there is no safe server-side stop
          // identity yet. Keep the POST alive just long enough to receive that
          // opaque id, then _rememberStreamRunId sends the exact Stop and aborts
          // this reader. Never fall back to a headerless session-wide cancel.
          abortNow = _stopExactRun(_sid, abortCtrl);
        }
      } catch (_) {}
    }
    if (abortCtrl && abortNow) {
      abortCtrl.abort();
      // Don't set to null here - let catch block handle it
    }
  }

  // ── Stall watchdog ──────────────────────────────────────────────
  // Auto-recover a turn whose browser stream died by reconnecting to the exact
  // detached server run. Returns false at the cap so the caller can surface
  // the failure instead of retrying forever.
  // Only auto-recover from connection-class failures (the genuine "silently
  // died" case). Deterministic errors — unsupported tools, HTTP 4xx/5xx, JSON
  // parse failures — will fail identically on retry, so surfacing them
  // immediately is both more honest and avoids wasting the nudge budget.
  function _tryAutoRecover(holder, accumulated, sessionId) {
    if (_autoNudges >= _AUTO_NUDGE_CAP) return false;
    _autoNudges++;
    if (holder && accumulated) {
      holder.dataset.raw = accumulated;
    }
    // The server run is detached and keeps its exact pinned model/tool state.
    // Reconnect to that run instead of submitting a new user turn, which would
    // cancel it, retry the selected model, and risk duplicating side effects.
    setTimeout(async () => {
      // The stream that died may not be the chat the user is now looking at —
      // never attach the recovery reader to the wrong conversation.
      if (sessionId && sessionModule.getCurrentSessionId() !== sessionId) return;
      const resumed = await resumeStream(sessionId, holder || null);
      if (!resumed && holder && holder.isConnected) {
        const body = holder.querySelector('.body');
        if (body) typewriterInto(body, 'Connection lost. The existing run could not be resumed.');
      }
    }, 200);
    return true;
  }

  function _removeStallBanner() {
    const b = document.getElementById('stall-banner');
    if (b) b.remove();
    _stallBannerShown = false;
  }
  function _showStallBanner(secs) {
    if (document.getElementById('stall-banner')) return;
    _stallBannerShown = true;
    const box = document.getElementById('chat-history');
    if (!box) return;
    const bar = document.createElement('div');
    bar.id = 'stall-banner';
    bar.className = 'stall-banner';
    const mins = Math.floor(secs / 60);
    const label = mins >= 1 ? `${mins}m` : `${secs}s`;
    bar.innerHTML = `<span class="stall-banner-txt">Quiet for ${label} — still working?</span>`;
    const cont = document.createElement('button');
    cont.className = 'stall-banner-btn';
    cont.textContent = 'Nudge it';
    cont.title = 'Stop the stalled stream and ask it to continue';
    cont.addEventListener('click', () => {
      _removeStallBanner();
      const mi = uiModule.el('message');
      if (mi) {
        mi.value = 'Are you still working? If you stopped, continue exactly where you left off and finish the task.';
        const sb = document.querySelector('.send-btn');
        if (sb) sb.click();
      }
    });
    const stop = document.createElement('button');
    stop.className = 'stall-banner-btn stall-banner-stop';
    stop.textContent = 'Stop';
    stop.addEventListener('click', () => { _removeStallBanner(); abortCurrentRequest(true); });
    bar.appendChild(cont);
    bar.appendChild(stop);
    box.appendChild(bar);
    if (uiModule.scrollHistory) uiModule.scrollHistory();
  }
  async function _probeStaleLocalStream() {
    const active = _getForegroundStreamState();
    if (!active || _staleStreamProbeInFlight) return;
    if (Date.now() - (active.lastActivity || _lastReaderActivity) < STALE_LOCAL_STREAM_MS) return;
    const sid = sessionModule.getCurrentSessionId && sessionModule.getCurrentSessionId();
    if (!sid) return;
    if (_backgroundStreams.has(sid) || (sessionModule.getCurrentSessionId && sessionModule.getCurrentSessionId() !== sid)) return;
    _staleStreamProbeInFlight = true;
    try {
      const res = await fetch(`${API_BASE}/api/chat/stream_status/${encodeURIComponent(sid)}`, {
        credentials: 'same-origin',
        cache: 'no-store',
      });
      if (!_getForegroundStreamState() || _backgroundStreams.has(sid)) return;
      // The server now reports "no active stream" as 200 {status:"idle"} (an
      // older server used 404); a body with status "streaming" means it is NOT
      // stale. Accept both so the watchdog keeps working across deploys.
      if (res.status !== 404 && !res.ok) return;
      let _probe = null;
      try { _probe = await res.json(); } catch (_) { _probe = null; }
      const _noActiveStream = res.status === 404 || (res.ok && _probe &&
        typeof _probe.status === 'string' && _probe.status !== 'streaming');
      if (!_noActiveStream) return;

      console.warn('[stream-watchdog] Local stream was stale and server has no active stream. Unlocking composer.');
      if (active.abortCtrl && !active.abortCtrl.signal.aborted) {
        active.abortCtrl._reason = 'stale-local';
        active.abortCtrl.abort();
      }
      _activeStreams.delete(sid);
      _syncForegroundStreamGlobals();
      _sendInFlight = false;
      if (_webLockRelease) {
        _webLockRelease();
        _webLockRelease = null;
      }
      const submitBtn = document.querySelector('.send-btn');
      if (submitBtn) updateSubmitButton('idle', submitBtn);
      const messageInput = uiModule.el('message');
      if (messageInput) messageInput.disabled = false;
      _drainQueuedAgentRequests();
    } catch (err) {
      console.warn('[stream-watchdog] Stream status probe failed:', err);
    } finally {
      _staleStreamProbeInFlight = false;
    }
  }

  function _startStallWatchdog() {
    // Keep the old noisy stall banner disabled. This watchdog only unlocks
    // a dead local stream after the backend confirms no active stream exists.
    if (_stallWatchdog) { clearInterval(_stallWatchdog); _stallWatchdog = null; }
    _removeStallBanner();
    _stallWatchdog = setInterval(_probeStaleLocalStream, 5000);
  }
  function _stopStallWatchdog() {
    if (_stallWatchdog) { clearInterval(_stallWatchdog); _stallWatchdog = null; }
    _removeStallBanner();
  }

  /** Show a "Cancelled by user" record in `holder` and persist an empty
   *  assistant placeholder server-side so the turn survives a refresh.
   *  Called from both abort paths when no tokens had streamed yet. */
  function _renderCancelledBubble(holder) {
    if (!holder) return;
    if (holder.dataset.cancelledRendered === '1') return;
    holder.dataset.cancelledRendered = '1';
    holder.dataset.raw = '';
    holder.style.display = '';
    const body = holder.querySelector('.body');
    if (body) {
      body.innerHTML = '';
      const indicator = document.createElement('div');
      indicator.className = 'stopped-indicator';
      const label = document.createElement('span');
      label.style.fontStyle = 'italic';
      label.style.opacity = '0.7';
      label.textContent = '[Cancelled by user]';
      indicator.appendChild(label);
      body.appendChild(indicator);
    }
    if (typeof createMsgFooter === 'function' && !holder.querySelector('.msg-footer')) {
      holder.appendChild(createMsgFooter(holder));
    }
    // Persist as an assistant message with stopped+cancelled metadata so the
    // chat-history loader renders the same indicator after a refresh.
    // Include the model name so the bubble header still shows which model
    // was running when the user hit Stop.
    const sid = sessionModule.getCurrentSessionId();
    if (sid) {
      let modelName = '';
      try { modelName = sessionModule.getCurrentModel?.() || ''; } catch {}
      // Fallback: pull from the holder's existing meta (the streaming
      // placeholder usually has the model set in the header already).
      if (!modelName) {
        modelName = holder.dataset.model
          || holder.querySelector('.msg-header .msg-model')?.textContent
          || '';
      }
      fetch(`${API_BASE}/api/session/${sid}/inject_messages`, {
        method: 'POST', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          messages: [{
            role: 'assistant',
            content: '',
            metadata: { stopped: true, cancelled: true, model: modelName },
          }],
        }),
      }).catch(() => {});
    }
  }

  /**
   * Detach current stream to run in background instead of aborting.
   * Called when user switches sessions mid-stream.
   */
  export function detachCurrentStream(sessionId) {
    const active = sessionId ? _activeStreams.get(sessionId) : _getForegroundStreamState();
    if (!active || !active.abortCtrl) {
      // Not streaming — fall through to abort
      abortCurrentRequest();
      return;
    }
    // The backend owns the detached run. Stop this tab's subscriber and its
    // delayed rendering; session re-entry will replay and follow the same run.
    if (active.cancelViewWork) active.cancelViewWork();

    const terminalSaved = _terminalSavedStreams.has(sessionId);
    // Store background stream state. A canonical terminal event can precede
    // its SSE error event; preserve completion if the user switches sessions
    // during that gap instead of creating a fresh running/error marker.
    _backgroundStreams.set(sessionId, {
      status: terminalSaved ? 'completed' : 'running',
      accumulated: currentAccumulated,
      sourcesHtml: '',
      findingsData: null,
      abortCtrl: active.abortCtrl,
      query: active.query || (active.holder ? (active.holder._researchQuery || '') : ''),
      metrics: null,
    });
    // Mark session with pulsing dot in sidebar
    if (!terminalSaved && sessionModule && sessionModule.markStreaming) {
      sessionModule.markStreaming(sessionId);
    } else if (terminalSaved && sessionModule && sessionModule.clearStreaming) {
      sessionModule.clearStreaming(sessionId);
    }
    active.abortCtrl._reason = 'detach';
    _activeStreams.delete(sessionId);
    if (!active.abortCtrl.signal.aborted) active.abortCtrl.abort();

    // Clear foreground state without cancelling the server-owned run.
    if (currentAbort === active.abortCtrl) currentAbort = null;
    if (currentHolder === active.holder) currentHolder = null;
    if (_streamSessionId === sessionId) _streamSessionId = null;
    currentAccumulated = '';
    _syncForegroundStreamGlobals();
    // Reset submit button so the new chat is ready to send
    const submitBtn = document.querySelector('.send-btn');
    if (submitBtn) updateSubmitButton('idle', submitBtn);
  }

  // _notifyStreamComplete and _insertStreamDoneToast now in chatStream.js
  var _notifyStreamComplete = chatStream.notifyStreamComplete;
  var _insertStreamDoneToast = chatStream.insertStreamDoneToast;

  /**
   * Live-resume a chat run still streaming detached on the server (#2539).
   *
   * On session re-entry, GET /api/chat/resume/{id} replays the run's buffer then
   * streams live; reply tokens render as they arrive. On completion a plain text
   * reply is finalized in place (canonical bubble via chatRenderer.addMessage, no
   * reload); a "rich" reply (tool calls, sources, doc streaming, multi-round) is
   * reloaded from the DB so its full render stays faithful. Returns true if it
   * attached, false to let the caller fall back to spinner+poll.
   */
  export async function resumeStream(sessionId, replaceHolder = null) {
    if (!sessionId) return false;
    if (hasActiveStream(sessionId)) return false;

    let res;
    try {
      res = await fetch(`${API_BASE}/api/chat/resume/${sessionId}`);
    } catch (e) {
      return false;
    }
    if (!res.ok || !res.body) return false;
    const resumeRunId = res.headers.get('X-Odysseus-Run-Id') || '';
    if (resumeRunId) _streamRunIds.set(sessionId, resumeRunId);

    const box = document.getElementById('chat-history');
    if (!box) return false;
    if (replaceHolder && replaceHolder.parentNode) replaceHolder.remove();

    // Block duplicate re-attach attempts while this reader is live. A dedicated
    // set (not _backgroundStreams) so checkBackgroundStream doesn't mistake this
    // for a same-tab POST stream and spawn its own spinner+poll on re-entry.
    _resumingStreams.add(sessionId);
    _backgroundStreams.delete(sessionId);
    const submitBtn = document.querySelector('.send-btn');
    if (submitBtn) updateSubmitButton('streaming', submitBtn);
    if (sessionModule && sessionModule.markStreaming) sessionModule.markStreaming(sessionId);

    const holder = document.createElement('div');
    holder.className = 'msg msg-ai';
    const meta = sessionModule.getSessions().find(s => s.id === sessionId);
    const roleLabel = _shortModel(meta && meta.model);
    const roleTs = new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
    holder.innerHTML = '<div class="role">' + uiModule.esc(roleLabel) +
      ' <span class="role-timestamp">' + roleTs + '</span></div>' +
      '<div class="body"><div class="stream-content"></div></div>';
    holder._requestedModel = meta && meta.model;
    holder._actualModel = holder._requestedModel;
    _applyModelColor(holder.querySelector('.role'), meta && meta.model);
    let roundHolder = holder;
    let contentDiv = holder.querySelector('.stream-content');
    const replayMarker = document.createComment('live-stream-turn');
    box.appendChild(replayMarker);
    const replayRendering = createTurnRendering({ root: box, start: replayMarker });
    box.appendChild(holder);
    const replayNodes = [holder];

    const spinner = spinnerModule.create('Generating response...', 'right');
    holder.querySelector('.body').appendChild(spinner.createElement());
    spinner.start();
    uiModule.scrollHistory();

    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    let roundText = '';
    let replayThinking = '';
    let replayMessageId = '';
    let docFenceOpened = false;
    let gotDelta = false;
    let leftSession = false;
    let metricsData = null;
    let replayError = null;
    let canonicalTerminalSeen = false;
    let currentToolBubble = null;
    let currentToolThread = null;
    // A question or tool approval the run ended on. Rendered once the replay
    // settles, with the same card the live stream and a reload show, so a chat
    // opened while its run was still going can still be answered with a click.
    let replayAskUser = null;
    // "Rich" responses (tool calls, sources, doc streaming, multi-round) need the
    // full canonical render, which is rebuilt from the saved DB record on reload.
    // Plain text replies can be finalized in place without a reload.
    let rich = false;

    const cleanup = () => {
      replayRendering.settle();
      try { spinner.destroy(); } catch (_) {}
      _resumingStreams.delete(sessionId);
      if (sessionModule.getCurrentSessionId && sessionModule.getCurrentSessionId() === sessionId) {
        if (submitBtn) updateSubmitButton('idle', submitBtn);
        if (sessionModule && sessionModule.clearStreaming) sessionModule.clearStreaming(sessionId);
        const input = uiModule.el && uiModule.el('message');
        if (input) input.disabled = false;
      }
    };

    const renderDelta = (event = {}, scroll = true) => {
      if (!roundHolder.isConnected || roundHolder.style.display === 'none'
          || (event.type === 'final_response' && currentToolThread?.isConnected
              && (roundHolder.compareDocumentPosition(currentToolThread) & Node.DOCUMENT_POSITION_FOLLOWING))) {
        const text = roundText;
        const thinking = replayThinking;
        startReplayRound();
        roundText = text;
        replayThinking = thinking;
      }
      contentDiv = roundHolder.querySelector('.body');
      const dt = markdownModule.normalizeThinkingMarkup(_streamDisplayText(roundText, { final: docFenceOpened }));
      if (docFenceOpened && !dt.trim()) {
        _showDocumentWritingStatus(contentDiv);
      } else {
        const source = (replayThinking ? `<think>${replayThinking}</think>` : '') + markdownModule.squashOutsideCode(dt);
        const html = markdownModule.processWithThinking
          ? markdownModule.processWithThinking(source)
          : markdownModule.mdToHtml(source);
        replayRendering.render({ body: contentDiv, html, raw: roundText, messageId: replayMessageId,
          render_owner: event.render_owner, replacement_scope: event.replacement_scope });
      }
      if (scroll) uiModule.scrollHistory();
    };

    const removeReplayNodes = () => {
      replayNodes.forEach(node => { if (node && node.parentNode) node.remove(); });
      replayMarker.remove();
    };

    const startReplayRound = () => {
      if (!roundText.trim() && roundHolder) roundHolder.style.display = 'none';
      if (currentToolThread) currentToolThread.classList.add('has-bottom');
      roundText = '';
      replayThinking = '';
      const next = document.createElement('div');
      next.className = 'msg msg-ai msg-continuation streaming';
      next.innerHTML = '<div class="body"><div class="stream-content"></div></div>';
      box.appendChild(next);
      replayNodes.push(next);
      roundHolder = next;
      contentDiv = next.querySelector('.stream-content');
      currentToolBubble = null;
      currentToolThread = null;
    };

    const startReplayTool = (json) => {
      try { spinner.destroy(); } catch (_) {}
      if (!roundText.trim() && roundHolder) roundHolder.style.display = 'none';
      const thread = document.createElement('div');
      thread.className = 'agent-thread streaming' + (roundText.trim() ? ' has-top' : '');
      const node = document.createElement('div');
      node.className = 'agent-thread-node running';
      const command = String(json.command || json.args || '');
      const label = String(json.label || json.tool || 'Tool');
      const icon = renderToolIcon(json.tool || '', command, json) || '<span class="agent-thread-icon">▶</span>';
      node.innerHTML = '<div class="agent-thread-dot"></div><div class="agent-thread-header">' +
        icon + '<span class="agent-thread-tool">' + uiModule.esc(label) + '</span>' +
        '<span class="agent-thread-wave">▁▂▃</span></div><div class="agent-thread-content">' +
        (command ? '<pre class="agent-thread-cmd">' + uiModule.esc(command) + '</pre>' : '') + '</div>';
      thread.appendChild(node);
      box.appendChild(thread);
      replayNodes.push(thread);
      currentToolThread = thread;
      currentToolBubble = node;
      uiModule.scrollHistory();
    };

    const finishReplayTool = (json) => {
      if (!currentToolBubble) return;
      const ok = json.exit_code === 0 || json.exit_code == null;
      const command = String(json.command || json.args || '');
      const output = String(json.output || '');
      const label = String(json.label || json.tool || 'Tool');
      const icon = renderToolIcon(json.tool || '', command, json) || '';
      currentToolBubble.className = 'agent-thread-node' + (ok ? '' : ' error');
      currentToolBubble.innerHTML = '<div class="agent-thread-dot"></div><div class="agent-thread-header">' +
        '<span class="agent-thread-icon">' + (ok ? '✓' : '✗') + '</span>' + icon +
        '<span class="agent-thread-tool">' + uiModule.esc(label) + '</span>' +
        '<span class="agent-thread-status">' + (ok ? 'done' : 'failed') + '</span>' +
        '<span class="agent-thread-chevron" aria-hidden="true"></span></div>' +
        '<div class="agent-thread-content">' +
        (command ? '<pre class="agent-thread-cmd">' + uiModule.esc(command) + '</pre>' : '') +
        (output ? '<details class="agent-tool-output"><summary>Output</summary><pre>' + uiModule.esc(output) + '</pre></details>' : '') +
        '</div>';
      if (currentToolThread) currentToolThread.classList.remove('streaming');
    };

    try {
      readLoop:
      while (true) {
        // User left this session: stop rendering, the run continues server-side.
        if (sessionModule.getCurrentSessionId &&
            sessionModule.getCurrentSessionId() !== sessionId) {
          leftSession = true;
          try { await reader.cancel(); } catch (_) {}
          break;
        }
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        const parts = buffer.split('\n\n');
        buffer = parts.pop();
        for (const part of parts) {
          const eventIsError = part.split('\n').some(l => l.trim() === 'event: error');
          if (eventIsError) rich = true;
          const line = part.split('\n').find(l => l.startsWith('data: '));
          if (!line) continue;
          const payload = line.slice(6);
          if (payload === '[DONE]') {
            try { await reader.cancel(); } catch (_) {}
            break readLoop;
          }
          let json;
          try { json = JSON.parse(payload); } catch (_) { continue; }
          if (eventIsError || ['stable', 'complete', 'error', 'agent_terminal', 'chat_terminal'].includes(json.type)) replayRendering.settle();
          if (eventIsError) {
            replayError = createTerminalStreamError(json);
          } else if (json.type === 'final_response') {
            const finalText = String(json.content || json.delta || '');
            if (!finalText.trim()) continue;
            if (!replayRendering.accepts(json)) continue;
            roundText = finalText;
            gotDelta = true;
            try { spinner.destroy(); } catch (_) {}
            renderDelta(json);
            if (json.photo_editor_action) renderPhotoEditorApplyButton(roundHolder, json.photo_editor_action);
            replayRendering.settle();
          } else if (json.delta) {
            if (!replayRendering.accepts(json)) continue;
            if (!json.thinking && json.render_owner === 'streamed' && json.replacement_scope === 'turn') {
              roundText = '';
            }
            if (json.thinking) replayThinking += json.delta;
            else
            roundText += json.delta;
            if (!docFenceOpened && (roundText.includes('```create_document\n') || roundText.includes('```document\n') || roundText.includes('```documen\n'))) {
              docFenceOpened = true;
              rich = true;
            }
            if (!gotDelta) { gotDelta = true; try { spinner.destroy(); } catch (_) {} }
            renderDelta(json);
          } else if (json.type === 'doc_stream_open') {
            rich = true;
            if (documentModule) documentModule.streamDocOpen(json.title || '', json.lang || '');
          } else if (json.type === 'doc_stream_delta') {
            rich = true;
            if (documentModule) documentModule.streamDocDelta(json.content || json.delta || '');
          } else if (json.type === 'metrics') {
            metricsData = json.data || metricsData;
            if (metricsData && resumeRunId) {
              metricsData._costRecordId = _metricsCostRecordId(resumeRunId, json);
            }
            if (metricsData) {
              chatRenderer.recordSessionMetricsCost(metricsData, sessionId);
            }
          } else if (json.type === 'message_saved') {
            replayMessageId = String(json.id || '');
          } else if (json.type === 'ask_user') {
            rich = true;
            replayAskUser = json.data || null;
          } else if (json.type === 'fallback') {
            // Replay can attach after the selected route has already failed.
            // Reflect the fallback immediately, then reload the canonical
            // multi-round record when the detached run completes.
            rich = true;
            const fallbackHolder = applyModelRouteEventState(json, holder, null, meta && meta.model);
            if (fallbackHolder) {
              _setRoleModelLabel(
                fallbackHolder.querySelector('.role'),
                fallbackHolder._requestedModel,
                fallbackHolder._actualModel,
                {
                  reason: json.reason,
                  requestedEndpointId: fallbackHolder._requestedEndpointId,
                  requestedEndpointLabel: fallbackHolder._requestedEndpointLabel,
                  actualEndpointId: fallbackHolder._actualEndpointId,
                  actualEndpointLabel: fallbackHolder._actualEndpointLabel,
                },
              );
            }
            uiModule.showToast(
              'Fallback: ' + _shortModel(json.selected_model || '') + ' failed — answered by ' +
              _shortModel(json.answered_by || ''),
              6000,
            );
          } else if (json.type === 'model_actual') {
            rich = true;
            const modelHolder = applyModelRouteEventState(json, holder, null, meta && meta.model);
            if (modelHolder) {
              _setRoleModelLabel(
                modelHolder.querySelector('.role'),
                modelHolder._requestedModel,
                modelHolder._actualModel,
                {
                  requestedEndpointId: modelHolder._requestedEndpointId,
                  requestedEndpointLabel: modelHolder._requestedEndpointLabel,
                  actualEndpointId: modelHolder._actualEndpointId,
                  actualEndpointLabel: modelHolder._actualEndpointLabel,
                },
              );
            }
          } else if (json.type === 'agent_terminal' || json.type === 'chat_terminal') {
            // The server has already persisted canonical partial content plus
            // a sanitized failure note and actual route provenance.  Do not
            // finalize replayed deltas as a successful local-only answer.
            rich = true;
            canonicalTerminalSeen = true;
            metricsData = json.data || metricsData;
            if (metricsData && resumeRunId) {
              metricsData._costRecordId = _metricsCostRecordId(resumeRunId, json);
            }
            if (metricsData) displayMetrics(holder, metricsData);
          } else if (json.type === 'tool_start' || json.type === 'tool_output' ||
                     json.type === 'tool_progress' || json.type === 'agent_step' ||
                     json.type === 'web_sources' || json.type === 'rag_sources' ||
                     json.type === 'research_progress' || json.type === 'research_sources' ||
                     json.type === 'research_findings' || json.type === 'research_done') {
            rich = true;
            if (json.type === 'tool_start') {
              startReplayTool(json);
            } else if (json.type === 'tool_output') {
              finishReplayTool(json);
            } else if (json.type === 'tool_progress' && currentToolBubble) {
              const target = currentToolBubble.querySelector('.agent-thread-content');
              if (target && (json.tail || json.message)) {
                let progress = target.querySelector('.agent-thread-tail');
                if (!progress) {
                  progress = document.createElement('pre');
                  progress.className = 'agent-thread-tail';
                  target.appendChild(progress);
                }
                progress.textContent = String(json.tail || json.message || '');
              }
            } else if (json.type === 'agent_step') {
              if (replayRendering.accepts(json) && startsContinuationRound(json)) startReplayRound();
            }
          }
        }
      }
    } catch (e) {
      // Network drop or parse failure: fall through to the canonical reload.
      rich = true;
    }

    cleanup();
    if (docFenceOpened) _finishDocumentWritingStatus(holder, true);
    if (leftSession) { removeReplayNodes(); return true; }

    const onThisSession = sessionModule.getCurrentSessionId &&
                          sessionModule.getCurrentSessionId() === sessionId;

    // A failure before substantive output has no persisted assistant record to
    // recover through a canonical reload. Keep its sanitized provider/request
    // error visible in the replay holder instead of deleting the only evidence.
    if (onThisSession && replayError && !canonicalTerminalSeen) {
      const errorDiv = document.createElement('div');
      errorDiv.style.cssText = 'color: var(--color-error); font-style: italic; padding: 4px 0;';
      errorDiv.textContent = `[Error: ${replayError.message}]`;
      contentDiv.appendChild(errorDiv);
      uiModule.scrollHistory();
      return true;
    }

    const isReplayCurrent = () => sessionModule.getCurrentSessionId() === sessionId
      && replayMarker.parentNode === box
      && (!resumeRunId || _streamRunIds.get(sessionId) === resumeRunId);
    if (!onThisSession || !isReplayCurrent()) { removeReplayNodes(); return true; }
    const scrollSnapshot = uiModule.captureHistoryScroll?.();
    // Reconcile only this saved answer. Rebuilding history would discard open
    // tool cards and resurrect drafts in clients with older history renderers.
    if (replayMessageId) {
      try {
        const savedResponse = await fetch(`${API_BASE}/api/history/${encodeURIComponent(sessionId)}?limit=12`);
        if (savedResponse.ok && isReplayCurrent()) {
          const data = await savedResponse.json();
          if (!isReplayCurrent()) { removeReplayNodes(); return true; }
          const saved = (data.history || []).find(message => message.role === 'assistant'
            && String(message.metadata?._db_id || '') === replayMessageId);
          if (saved) {
            metricsData = { ...metricsData, ...saved.metadata };
            roundText = String(saved.content || '');
            if (roundText.trim()) renderDelta(saved.metadata || {}, false);
            // The saved record is authoritative: it says whether the
            // question is still open (a reload renders it from here too).
            const pending = (saved.metadata?.tool_events || []).map(ev => ev?.ask_user).filter(Boolean).at(-1);
            if (pending) replayAskUser = pending;
          }
        }
      } catch (error) {
        console.warn('Could not reconcile resumed answer:', error);
      }
    }
    if (!isReplayCurrent()) { removeReplayNodes(); return true; }
    const target = roundHolder?.isConnected && roundHolder.style.display !== 'none'
      ? roundHolder : currentToolThread;
    if (target) {
      target.classList.remove('streaming');
      if (replayMessageId) target.dataset.dbId = replayMessageId;
      if (target.classList.contains('msg-ai')) {
        target.dataset.raw = roundText;
        if (!target.querySelector('.msg-footer')) target.appendChild(createMsgFooter(target));
        const body = target.querySelector('.body');
        if (body && !body.querySelector('.sources-section')) {
          const sources = metricsData?.web_sources || metricsData?.research_sources;
          if (sources?.length) body.insertAdjacentHTML('afterbegin', chatRenderer.buildSourcesBox(sources, metricsData.web_sources ? 'web' : 'research'));
          if (metricsData?.research_findings?.length) body.insertAdjacentHTML('beforeend', chatRenderer.buildFindingsBox(metricsData.research_findings));
        }
        if (body && metricsData?.rag_sources?.length && !body.querySelector('.rag-sources')) {
          body.insertAdjacentHTML('beforeend', chatRenderer.buildRagSourcesBox(metricsData.rag_sources));
        }
      }
      if (metricsData) displayMetrics(target, metricsData);
    }
    replayRendering.settle();
    replayMarker.remove();
    uiModule.restoreHistoryScroll?.(scrollSnapshot);
    if (replayAskUser && !replayAskUser.resolved) chatRenderer.renderAskUserCard(replayAskUser);
    return true;
  }

  /**
   * Check for background streams when switching to a session.
   * Called after history loads on session switch.
   */
  export function checkBackgroundStream(sessionId) {
    if (!sessionId || !_backgroundStreams.has(sessionId)) return;
    var entry = _backgroundStreams.get(sessionId);

    if (entry.status === 'completed') {
      // Response is already saved to DB and will appear in history — just clean up
      _backgroundStreams.delete(sessionId);
      _syncForegroundStreamGlobals();
      return;
    }

    if (entry.status === 'error') {
      _backgroundStreams.delete(sessionId);
      _syncForegroundStreamGlobals();
      var box = document.getElementById('chat-history');
      if (box) {
        var errHolder = document.createElement('div');
        errHolder.className = 'msg msg-ai';
        errHolder.innerHTML = '<div class="body"><i style="color: var(--color-error);">[Background stream encountered an error]</i></div>';
        box.appendChild(errHolder);
      }
      return;
    }

    if (entry.status === 'running') {
      // The local subscriber was intentionally detached. Remove the local
      // marker so sessions.js can attach /api/chat/resume and render the
      // buffered structured events from the server.
      _backgroundStreams.delete(sessionId);
      _syncForegroundStreamGlobals();
    }
  }

  // Tag short single-line code blocks with .pre-compact so the CSS can
  // render the Run/Edit/Copy buttons as a slim row that doesn't make a
  // 1-line bash block taller than its own contents.
  function _markCompactPre(pre) {
    const code = pre.querySelector('code');
    if (!code) return;
    const txt = code.textContent || '';
    // Count visible lines — ignore trailing newline (common with fenced
    // blocks) and treat any empty extra line as not a real second line.
    const lines = txt.replace(/\n+$/, '').split('\n');
    const compact = lines.length <= 1 && txt.length < 200;
    pre.classList.toggle('pre-compact', compact);
  }
  function _scanCompactPres(root) {
    if (!root || !root.querySelectorAll) return;
    root.querySelectorAll('pre').forEach(_markCompactPre);
  }
  // Global observer so any <pre> added anywhere in the app (chat stream,
  // chat re-renders, document library chat previews, slash commands,
  // research previews, etc.) gets tagged without each call site needing
  // to remember.
  (function _initCompactPreObserver() {
    if (window._cmpPreObserverWired) return;
    window._cmpPreObserverWired = true;
    _scanCompactPres(document.body);
    const obs = new MutationObserver((muts) => {
      for (const m of muts) {
        for (const n of m.addedNodes) {
          if (n.nodeType !== 1) continue;
          if (n.tagName === 'PRE') _markCompactPre(n);
          if (n.querySelectorAll) _scanCompactPres(n);
        }
      }
    });
    obs.observe(document.body, { childList: true, subtree: true });
  })();

  /**
   * Initialize event listeners
   */
  export function initListeners() {
    // Global event delegation for copy-code buttons
    document.addEventListener('click', (e) => {
      const btn = e.target.closest('.copy-code');
      if (!btn) return;
      e.stopPropagation();
      const code = btn.getAttribute('data-code');
      if (code && uiModule) {
        uiModule.copyToClipboard(code);
        // Visual feedback: swap the icon to a checkmark (regular size)
        // and add .copied which the CSS uses to flash green + pulse.
        // For slim/.pre-compact buttons the label text comes from a
        // CSS ::before — swap it via data-state so we don't break the
        // text-button layout.
        const origHTML = btn.innerHTML;
        const isCompact = !!btn.closest('pre.pre-compact');
        if (!isCompact) {
          btn.innerHTML = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>';
        }
        btn.classList.add('copied');
        btn.dataset.state = 'copied';
        setTimeout(() => {
          if (!isCompact) btn.innerHTML = origHTML;
          btn.classList.remove('copied');
          delete btn.dataset.state;
        }, 1500);
      }
    });

    // Run code button delegation
    document.addEventListener('click', (e) => {
      const btn = e.target.closest('.run-code');
      if (!btn) return;
      if (!markdownModule || typeof markdownModule.isTrustedCodeRunButton !== 'function' || !markdownModule.isTrustedCodeRunButton(btn)) return;
      e.stopPropagation();
      if (codeRunnerModule) codeRunnerModule.run(btn, { trusted: true });
    });

    // Edit code button delegation — toggle contentEditable on the code element
    document.addEventListener('click', (e) => {
      const btn = e.target.closest('.edit-code');
      if (!btn) return;
      e.stopPropagation();
      const pre = btn.closest('pre');
      if (!pre) return;
      const codeEl = pre.querySelector('code');
      if (!codeEl) return;
      const isEditing = codeEl.contentEditable !== 'false' && codeEl.contentEditable !== 'inherit';
      if (isEditing) {
        // Save: exit edit mode, update data-code on copy/run buttons
        codeEl.contentEditable = 'false';
        codeEl.classList.remove('editing');
        pre.classList.remove('editing');
        const newCode = codeEl.textContent;
        const copyBtn = pre.querySelector('.copy-code');
        if (copyBtn) copyBtn.setAttribute('data-code', newCode);
        const runBtn = pre.querySelector('.run-code');
        if (runBtn) runBtn.setAttribute('data-code', newCode);
        // Swap icon back to pencil
        btn.innerHTML = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"/><path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"/></svg>';
        btn.title = 'Edit';
        btn.classList.remove('active');
      } else {
        // Enter edit mode. Firefox (especially on mobile) historically lacks
        // contentEditable="plaintext-only" — setting it there leaves the block
        // non-editable, so the tap "just gets a checkmark" with no way to type.
        // Fall back to "true" when plaintext-only didn't take.
        try { codeEl.contentEditable = 'plaintext-only'; } catch (_) { /* unsupported value */ }
        if (codeEl.contentEditable !== 'plaintext-only') codeEl.contentEditable = 'true';
        codeEl.classList.add('editing');
        pre.classList.add('editing');
        // preventScroll keeps the page from jumping to the codeblock when
        // focusing the editable on mobile — the browser would otherwise
        // scroll it into view above the keyboard, which reads as "auto-
        // scroll triggered by clicking Edit".
        try { codeEl.focus({ preventScroll: true }); } catch (_) { codeEl.focus(); }
        // Swap icon to checkmark
        btn.innerHTML = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>';
        btn.title = 'Done editing';
        btn.classList.add('active');
      }
    });

    // Tapping a code block body (not its buttons) toggles the overlay
    // copy/edit/run buttons, which otherwise cover the text on mobile.
    document.addEventListener('click', (e) => {
      if (e.target.closest('.copy-code, .edit-code, .run-code')) return;
      const pre = e.target.closest('pre');
      if (!pre || !pre.querySelector('.copy-code')) return;
      // Don't hide while editing — the buttons (incl. the Done checkmark) matter.
      if (pre.classList.contains('editing')) return;
      pre.classList.toggle('buttons-hidden');
    });

    // Position copy/run buttons top or bottom based on viewport position
    // — DESKTOP ONLY. On mobile this was constantly retriggering on tap
    // (synthetic mouseenter) and made the buttons jump, so the user's
    // finger landed on the moved target. Keep them pinned at the top on
    // touch — no auto-repositioning.
    document.addEventListener('mouseenter', (e) => {
      if (window.matchMedia('(max-width: 768px)').matches) return;
      const pre = e.target.closest ? e.target.closest('pre') : null;
      if (!pre || pre.dataset.btnPosComputed) return;
      const rect = pre.getBoundingClientRect();
      const threshold = window.innerHeight * 0.35;
      const isBottom = rect.top < threshold;
      const copyBtn = pre.querySelector('.copy-code');
      if (copyBtn) copyBtn.classList.toggle('bottom', isBottom);
      const editBtn = pre.querySelector('.edit-code');
      if (editBtn) editBtn.classList.toggle('bottom', isBottom);
      const runBtn = pre.querySelector('.run-code');
      if (runBtn) runBtn.classList.toggle('bottom', isBottom);
      pre.dataset.btnPosComputed = '1';
    }, true);

    // A hidden browser tab may throttle timers and delivery for an arbitrary
    // amount of time. The detached backend run is authoritative, so becoming
    // visible must never abort an otherwise healthy run. Buffered SSE data will
    // catch up naturally; genuine connection failures use resumeStream(), and
    // the status probe only unlocks the composer when the server confirms that
    // no run exists.
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState !== 'visible') {
        for (const active of _activeStreams.values()) active.wasAway = true;
        return;
      }
      _restoreQueuedRequestsForCurrentSession();
      _probeStaleLocalStream().then(() => {
        _drainQueuedAgentRequests();
      }).catch(err => {
        console.warn('[tab-recovery] Server status probe failed:', err);
      });
    });

    // On mobile, fade out welcome text when keyboard opens to prevent overlap
    if (window.innerWidth <= 768) {
      const msgInput = document.getElementById('message');
      if (msgInput) {
        msgInput.addEventListener('focus', () => {
          const ws = document.getElementById('welcome-screen');
          if (ws && !ws.classList.contains('hidden')) {
            ws.classList.add('kb-hidden');
          }
        });
        msgInput.addEventListener('blur', () => {
          const ws = document.getElementById('welcome-screen');
          if (ws && !ws.classList.contains('hidden')) {
            // Delay re-show so tapping within chatbox doesn't flash
            setTimeout(() => {
              if (document.activeElement !== msgInput) {
                ws.classList.remove('kb-hidden');
              }
            }, 200);
          }
        });
      }
    }

    // If the browser discarded and restored this tab, reload the current session
    // so the user sees the server-saved partial response instead of a blank page
    if (document.wasDiscarded) {
      console.warn('[tab-recovery] Tab was discarded by browser — reloading session');
      setTimeout(() => {
        var _sid = sessionModule && sessionModule.getCurrentSessionId();
        if (_sid) sessionModule.selectSession(_sid);
      }, 500);
    }
  }

  /**
   * Regenerate response: truncate history to the user message before this AI message,
   * then re-submit that user message.
   */
  /**
   * Let the composer's send button submit an inline message edit instead of
   * starting a new chat while one is open.
   */
  let _pendingMessageEditSubmit = null;
  function _setPendingMessageEdit(submit) {
    _pendingMessageEditSubmit = typeof submit === 'function' ? submit : null;
    window.__odysseusMessageEdit = _pendingMessageEditSubmit
      ? { submit: _pendingMessageEditSubmit }
      : null;
    try { window._updateSendBtnIcon?.(); } catch (_) {}
  }

  /**
   * Edit a user message: show an input, truncate to before it, resubmit the edited text.
   */
  // Recover attached file IDs from rendered user bubbles, including older
  // image previews that were rendered before data-file-id was stamped.
  function _userMessageAttachmentIds(msgElement) {
    if (!msgElement) return [];
    const els = msgElement.querySelectorAll('[data-file-id]');
    const ids = Array.from(els).map(el => el.dataset.fileId).filter(Boolean);
    if (!ids.length) {
      const images = msgElement.querySelectorAll('.attach-image-preview img, .attach-card img');
      for (const image of images) {
        const match = (image.getAttribute('src') || '').match(/\/api\/upload\/([A-Za-z0-9_\-]+)/);
        if (match && match[1] && !ids.includes(match[1])) ids.push(match[1]);
      }
    }
    return ids;
  }

  export async function editUserMessage(userMsgElement) {
    const box = document.getElementById('chat-history');
    const allMsgs = Array.from(box.querySelectorAll('.msg'));
    const msgIndex = allMsgs.indexOf(userMsgElement);
    if (msgIndex < 0) return;

    const bodyEl = userMsgElement.querySelector('.body');
    let currentText = (userMsgElement.dataset.raw || (bodyEl ? bodyEl.textContent : '') || '').trim();
    currentText = currentText.replace(/\s*\[\d+ attachment\(s\)\]$/, '');

    // Replace body with an editable textarea
    const editor = document.createElement('textarea');
    editor.className = 'edit-textarea';
    editor.value = currentText;
    editor.rows = Math.max(2, currentText.split('\n').length);

    const btnRow = document.createElement('div');
    btnRow.style.cssText = 'display:flex; gap:6px; margin-top:4px;';

    const saveBtn = document.createElement('button');
    saveBtn.className = 'edit-save-btn';
    saveBtn.type = 'button';
    saveBtn.title = 'Send edited message';
    saveBtn.innerHTML = '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 19V5"></path><path d="m5 12 7-7 7 7"></path></svg><span>Send</span>';
    const cancelBtn = document.createElement('button');
    cancelBtn.className = 'edit-cancel-btn';
    cancelBtn.type = 'button';
    cancelBtn.title = 'Cancel editing';
    cancelBtn.innerHTML = '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" aria-hidden="true"><line x1="18" y1="6" x2="6" y2="18"></line><line x1="6" y1="6" x2="18" y2="18"></line></svg><span>Cancel</span>';
    btnRow.appendChild(saveBtn);
    btnRow.appendChild(cancelBtn);

    const originalHTML = bodyEl.innerHTML;
    bodyEl.innerHTML = '';
    bodyEl.appendChild(editor);
    bodyEl.appendChild(btnRow);
    editor.focus();

    cancelBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      _setPendingMessageEdit(null);
      bodyEl.innerHTML = originalHTML;
    });

    saveBtn.addEventListener('click', async (e) => {
      e.stopPropagation();
      const newText = editor.value.trim();
      if (!newText) return;
      const editAttachmentIds = _userMessageAttachmentIds(userMsgElement);

      const sessionId = sessionModule.getCurrentSessionId();
      if (!sessionId) return;
      _setPendingMessageEdit(null);

      // Everything after the original reply to this message would also be
      // destroyed. Cancelling leaves the editor open with the draft intact.
      const extraCount = allMsgs.length - msgIndex - 2;
      const choice = await _confirmTruncateIfDestructive(extraCount, 'edit');
      if (!choice) return;
      if (choice === 'fork') {
        // Branch just before this user turn and send the edit there; this
        // chat keeps the original message and everything after it.
        try {
          await _forkAndSend(msgIndex, userMsgElement.dataset.dbId || '', newText, editAttachmentIds);
          bodyEl.innerHTML = originalHTML;
        } catch (err) {
          console.error('Fork failed:', err);
          if (uiModule) uiModule.showError('Fork failed: ' + err.message);
        }
        return;
      }

      const keepCount = msgIndex;
      // Cut at the message's database id: msgIndex counts only the messages
      // loaded in the page, so it is too small when older history has not
      // been scrolled in yet.
      const editBeforeId = userMsgElement.dataset.dbId || '';
      try {
        const editTruncate = await fetch(`${API_BASE}/api/session/${sessionId}/truncate`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(editBeforeId ? { before_msg_id: editBeforeId } : { keep_count: keepCount })
        });
        if (!editTruncate.ok) throw new Error('Server error ' + editTruncate.status);

        // Remove DOM elements from msgIndex onward
        for (let i = allMsgs.length - 1; i >= msgIndex; i--) {
          allMsgs[i].remove();
        }

        // The edited user turn still refers to its original attachments.
        _pendingRegenAttachments = editAttachmentIds;
        // Submit the edited text
        const messageInput = uiModule.el('message');
        messageInput.value = newText;
        const submitBtn = document.querySelector('.send-btn');
        if (submitBtn) submitBtn.click();
      } catch (err) {
        console.error('Edit failed:', err);
        if (uiModule) uiModule.showError('Edit failed: ' + err.message);
        bodyEl.innerHTML = originalHTML;
      }
    });

    _setPendingMessageEdit(() => saveBtn.click());

    // Also submit on Enter (without shift)
    editor.addEventListener('keydown', (e) => {
      const isMobile = window.innerWidth <= 768

      if (e.key === 'Enter' && !e.shiftKey && !e.isComposing && !isMobile) {
        e.preventDefault();
        saveBtn.click();
      }
    });
  }

  // Regenerate, resend and edit permanently delete (server-side truncate)
  // everything after the point clicked. Ask first unless nothing comes after
  // it (extraCount 0), offering a fork that leaves this chat untouched.
  // Resolves to 'proceed', 'fork', or null (cancelled).
  const _TRUNCATE_ACTIONS = {
    regenerate: { lead: 'Regenerating here', confirmText: 'Delete and regenerate' },
    resend: { lead: 'Resending this message', confirmText: 'Delete and resend' },
    edit: { lead: 'Sending this edit', confirmText: 'Delete and send' },
  };
  async function _confirmTruncateIfDestructive(extraCount, action = 'regenerate') {
    if (extraCount <= 0) return 'proceed';
    const { lead, confirmText } = _TRUNCATE_ACTIONS[action] || _TRUNCATE_ACTIONS.regenerate;
    const result = await uiModule.styledConfirm(
      `${lead} will also permanently delete the ${extraCount} ` +
      `message${extraCount === 1 ? '' : 's'} after it. This can't be undone. ` +
      `Fork from here keeps this chat as it is and continues in a new one instead.`,
      { confirmText, alternateText: 'Fork from here', cancelText: 'Cancel', danger: true }
    );
    if (result === 'alternate') return 'fork';
    return result ? 'proceed' : null;
  }

  // Copy the first `keepCount` messages of the current chat into a new chat
  // and switch to it. Returns the new session id; throws on failure so callers
  // that replay an action in the fork can stop before sending anything.
  // Fork by message id when the element has one (before it, or through it);
  // keepCount is only a fallback, since it counts loaded messages only.
  async function _forkSessionAt(keepCount, beforeMsgId = '', throughMsgId = '') {
    const sessionId = sessionModule.getCurrentSessionId();
    if (!sessionId) throw new Error('No active chat');
    const res = await fetch(`${API_BASE}/api/session/${sessionId}/fork`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ keep_count: keepCount,
        ...(beforeMsgId ? { before_msg_id: beforeMsgId } : throughMsgId ? { through_msg_id: throughMsgId } : {}) }),
    });
    if (!res.ok) throw new Error(await res.text());
    const data = await res.json();
    await sessionModule.loadSessions();
    await sessionModule.selectSession(data.id);
    if (uiModule) uiModule.showToast(`Forked → ${data.name}`);
    return data.id;
  }

  // Fork before a user message and send `text` there; this chat is untouched.
  // `attachments` (if given) are re-sent only once the fork has succeeded.
  async function _forkAndSend(keepCount, beforeMsgId, text, attachments) {
    await _forkSessionAt(keepCount, beforeMsgId);
    if (attachments !== undefined) _pendingRegenAttachments = attachments;
    uiModule.el('message').value = text;
    document.querySelector('.send-btn')?.click();
  }

  /**
   * Resend a user message. By default this replaces from the selected user turn
   * so failed attempts do not remain in model context or SFT traces. Callers can
   * opt into append-only behavior with `{ append: true }`.
   */
  export async function resendUserMessage(userMsgElement, opts = {}) {
    const appendOnly = Boolean(opts && opts.append);
    const replaceFromHere = !appendOnly || Boolean(opts && opts.replaceFromHere);
    const box = document.getElementById('chat-history');
    const allMsgs = Array.from(box.querySelectorAll('.msg'));
    const msgIndex = allMsgs.indexOf(userMsgElement);
    if (msgIndex < 0) return;

    // Prefer dataset.raw (stripped original user text) over .body.textContent
    // — the latter slurps the rendered "View image description" collapsible
    // content too, which would then be sent back as the user's question and
    // the AI would reply to that gibberish instead of the actual prompt.
    const bodyEl = userMsgElement.querySelector('.body');
    let text = (userMsgElement.dataset.raw || (bodyEl ? bodyEl.textContent : '') || '').trim();
    text = text.replace(/\s*\[\d+ attachment\(s\)\]$/, '');

    const _ids = _userMessageAttachmentIds(userMsgElement);

    // Rescue: legacy bubbles may have stored the filename as the message
    // content (artifact of earlier broken resends). Don't re-send that as
    // the user prompt if we still have the file attached. Loosen the regex
    // to cover real-world camera/screenshot names with spaces, parens,
    // multi-dots: "Screen Shot 2026-05-28 at 4.05.32 PM.png", "IMG (1).JPG".
    if (text && _ids.length && /^[^\n\r]{1,200}\.(png|jpe?g|gif|webp|svg|bmp|heic|heif)$/i.test(text)) {
      text = '';
    }
    // Empty text + no attachments → tell the user instead of silently bailing.
    // The common case is a regen during a pre-upload race where the bubble
    // never had an `[data-file-id]` to scrape.
    if (!text && !_ids.length) {
      if (uiModule?.showError) uiModule.showError('Nothing to resend — message has no text and no attachments yet (try again after the upload finishes).');
      return;
    }

    const sessionId = sessionModule.getCurrentSessionId();
    if (!sessionId) return;

    try {
      if (replaceFromHere) {
        // Everything strictly after the immediate AI reply to this user
        // message would also be destroyed — that's the part a click on
        // Resend / "Regenerate message" doesn't expect to lose.
        const extraCount = allMsgs.length - msgIndex - 2;
        const choice = await _confirmTruncateIfDestructive(extraCount, 'resend');
        if (!choice) return;
        if (choice === 'fork') {
          // Branch just before this user turn and send it again there; this
          // chat keeps every message.
          await _forkAndSend(msgIndex, userMsgElement.dataset.dbId || '', text, _ids);
          return;
        }
        // Resend/regenerate trims history to this point before resubmitting so
        // the replacement request is the only copy the backend sees.
        const keepCount = msgIndex;
        const beforeMsgId = userMsgElement.dataset.dbId || '';
        const truncateBody = beforeMsgId ? { before_msg_id: beforeMsgId } : { keep_count: keepCount };
        const truncateRes = await fetch(`${API_BASE}/api/session/${sessionId}/truncate`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(truncateBody)
        });
        if (!truncateRes.ok) throw new Error('Server error ' + truncateRes.status);

        // Drop the selected user turn and every rendered trace after it,
        // including agent-thread tool history that is not a `.msg` bubble.
        let node = userMsgElement;
        while (node) {
          const prev = node;
          node = node.nextElementSibling;
          prev.remove();
        }
      }
      _pendingRegenAttachments = _ids;

      // Resubmit
      const messageInput = uiModule.el('message');
      messageInput.value = text;
      const submitBtn = document.querySelector('.send-btn');
      if (submitBtn) submitBtn.click();
    } catch (err) {
      console.error('Resend failed:', err);
      if (uiModule) uiModule.showError('Resend failed: ' + err.message);
    }
  }

  export async function regenerateFrom(aiMsgElement) {
    const box = document.getElementById('chat-history');
    const allMsgs = Array.from(box.querySelectorAll('.msg'));
    const aiIndex = allMsgs.indexOf(aiMsgElement);
    if (aiIndex < 0) return;

    // Find the preceding user message
    let userIndex = -1;
    let userText = '';
    let userMsgEl = null;
    for (let i = aiIndex - 1; i >= 0; i--) {
      if (allMsgs[i].classList.contains('msg-user')) {
        userIndex = i;
        userMsgEl = allMsgs[i];
        // Prefer dataset.raw (set by addMessage with the stripped, original
        // user text) over the rendered body's textContent — the latter
        // pulls in the "View image description" collapsible content too,
        // duplicating the OCR text on regen.
        const bodyEl = userMsgEl.querySelector('.body');
        userText = (userMsgEl.dataset.raw || (bodyEl ? bodyEl.textContent : '') || '').trim();
        userText = userText.replace(/\s*\[\d+ attachment\(s\)\]$/, '');
        break;
      }
    }

    if (userIndex < 0) {
      if (uiModule) uiModule.showError('Could not find the user message to regenerate');
      return;
    }

    // Everything strictly after the AI reply being regenerated would also
    // be destroyed — that's the part a click on "Regenerate from here"
    // doesn't expect to lose.
    const extraCount = allMsgs.length - aiIndex - 1;
    const choice = await _confirmTruncateIfDestructive(extraCount, 'regenerate');
    if (!choice) return;

    const _regenIds = _userMessageAttachmentIds(userMsgEl);

    // Rescue: earlier-version regens (before the dataset.raw fix) stored the
    // photo's filename as the user-message content. On a follow-up regen,
    // that filename would be sent back as the literal user prompt, so the
    // AI thinks the question is "blue_night_preview.jpg" and replies "that's
    // an image file". If userText is just a bare image filename and we have
    // attachments, drop it so the OCR text (or the image bytes for vision
    // models) is what the model actually sees.
    if (userText && _regenIds.length &&
        /^[^\n\r]{1,200}\.(png|jpe?g|gif|webp|svg|bmp|heic|heif)$/i.test(userText.trim())) {
      userText = '';
    }

    // A photo-only message has empty user text — regen must still proceed,
    // because the attachments themselves are the message. Bail only if there
    // is no text AND no attachments to send.
    if (!userText && !_regenIds.length) {
      if (uiModule) uiModule.showError('Nothing to regenerate — the user message has no text and no attachments');
      return;
    }

    const sessionId = sessionModule.getCurrentSessionId();
    if (!sessionId) return;

    if (choice === 'fork') {
      // Branch just before the user turn and send it again there, so the new
      // chat gets a fresh reply to the same message; this chat keeps every
      // message. No variants or hidden bubble: the fork starts without them.
      try {
        await _forkAndSend(userIndex, (userMsgEl && userMsgEl.dataset.dbId) || '', userText, _regenIds);
      } catch (err) {
        if (_pendingRegenAttachments === _regenIds) _pendingRegenAttachments = null;
        console.error('Fork failed:', err);
        if (uiModule) uiModule.showError('Fork failed: ' + err.message);
      }
      return;
    }

    // Save current response as a variant
    const oldRaw = aiMsgElement.dataset.raw || aiMsgElement.querySelector('.body')?.textContent || '';
    const oldHtml = aiMsgElement.querySelector('.body')?.innerHTML || '';
    let variants = [];
    try { variants = JSON.parse(aiMsgElement.dataset.variants || '[]'); } catch(_) {}
    if (variants.length === 0) {
      // First regen — save the original as variant 0
      variants.push({ raw: oldRaw, html: oldHtml, label: 'original' });
    }

    const keepCount = userIndex;
    // Same as resend: cut at the user message's database id, because
    // userIndex counts only the messages loaded in the page.
    const regenBeforeId = (userMsgEl && userMsgEl.dataset.dbId) || '';

    try {
      const regenTruncate = await fetch(`${API_BASE}/api/session/${sessionId}/truncate`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(regenBeforeId ? { before_msg_id: regenBeforeId } : { keep_count: keepCount })
      });
      // A refused cut (e.g. a stale id) must not stack a second reply.
      if (!regenTruncate.ok) throw new Error('Server error ' + regenTruncate.status);
      _pendingRegenAttachments = _regenIds;

      // Keep the original user bubble, but remove every rendered trace after
      // it, including agent-thread tool history between the user and AI bubble.
      let node = userMsgEl.nextElementSibling;
      while (node) {
        const prev = node;
        node = node.nextElementSibling;
        prev.remove();
      }

      // The old AI message was removed from DOM — it will be replaced by the new streaming response
      // But first, stash the variants data so we can transfer it to the new element
      _pendingVariants = variants;
      _pendingVariantLabel = 'regen';

      _hideUserBubble = true;
      _regenKeptUserBubble = userMsgEl;
      const messageInput = uiModule.el('message');
      messageInput.value = userText;
      const submitBtn = document.querySelector('.send-btn');
      if (submitBtn) submitBtn.click();

    } catch (err) {
      if (_pendingRegenAttachments === _regenIds) _pendingRegenAttachments = null;
      console.error('Regenerate failed:', err);
      if (uiModule) uiModule.showError('Regenerate failed: ' + err.message);
    }
  }

  // Pending variants from a regeneration — transferred to new streaming element
  let _pendingVariants = null;
  let _pendingVariantLabel = null;
  // File-ids carried over from the original user message during a regen, so
  // photos / OCR overrides survive into the new send. Consumed once.
  let _pendingRegenAttachments = null;
  // Read-only view for tests.
  export function _pendingRegenAttachmentIds() { return _pendingRegenAttachments; }

  /**
   * Called after streaming completes to attach variant navigation if this was a regen.
   */
  function _attachVariantNav(msgElement) {
    if (!_pendingVariants) return;
    const variants = _pendingVariants;
    _pendingVariants = null;

    // Add the new response as the latest variant
    const newRaw = msgElement.dataset.raw || msgElement.querySelector('.body')?.textContent || '';
    const newHtml = msgElement.querySelector('.body')?.innerHTML || '';
    const varLabel = _pendingVariantLabel || 'regen';
    _pendingVariantLabel = null;
    variants.push({ raw: newRaw, html: newHtml, label: varLabel });

    msgElement.dataset.variants = JSON.stringify(variants);
    msgElement.dataset.variantIndex = String(variants.length - 1);

    _renderVariantNav(msgElement, variants, variants.length - 1);

    // Persist variants to server
    const sid = sessionModule.getCurrentSessionId();
    if (sid) {
      fetch(`${API_BASE}/api/session/${sid}/update-last-meta`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ metadata: { variants: variants, variantIndex: variants.length - 1 } })
      }).catch(e => console.warn('update-last-meta (variants) failed:', e));
    }
  }

  const _VARIANT_ICONS = { regen: '\u21BB', shorter: '\u2702', simpler: '?', original: '\u25CB' };
  function _variantTagText(label) {
    return _VARIANT_ICONS[label] || _VARIANT_ICONS['original'];
  }

  function _renderVariantNav(msgElement, variants, currentIdx) {
    // Remove existing nav if any
    const old = msgElement.querySelector('.variant-nav');
    if (old) old.remove();

    if (variants.length < 2) return;

    const nav = document.createElement('span');
    nav.className = 'variant-nav';
    nav.addEventListener('click', (e) => e.stopPropagation());

    // Label showing what this variant is
    // Divider
    const divider = document.createElement('span');
    divider.className = 'variant-divider';
    divider.textContent = '|';
    nav.appendChild(divider);

    // Label
    const curVariant = variants[currentIdx];
    const tagLabel = document.createElement('span');
    tagLabel.className = 'variant-tag' + (curVariant?.label === 'shorter' ? ' variant-tag-scissors' : '');
    tagLabel.textContent = _variantTagText(curVariant?.label);
    nav.appendChild(tagLabel);

    // < button
    const prevBtn = document.createElement('button');
    prevBtn.className = 'variant-btn';
    prevBtn.textContent = '<';
    prevBtn.disabled = currentIdx === 0;
    prevBtn.addEventListener('click', (e) => { e.stopPropagation(); _switchVariant(msgElement, variants, currentIdx - 1); });
    nav.appendChild(prevBtn);

    // Clickable number for current index (click left number = go left, right = go right)
    const numLeft = document.createElement('button');
    numLeft.className = 'variant-num';
    numLeft.textContent = String(currentIdx + 1);
    numLeft.disabled = currentIdx === 0;
    numLeft.addEventListener('click', (e) => { e.stopPropagation(); _switchVariant(msgElement, variants, currentIdx - 1); });
    nav.appendChild(numLeft);

    const slash = document.createElement('span');
    slash.className = 'variant-slash';
    slash.textContent = '/';
    nav.appendChild(slash);

    const numRight = document.createElement('button');
    numRight.className = 'variant-num';
    numRight.textContent = String(variants.length);
    numRight.disabled = currentIdx === variants.length - 1;
    numRight.addEventListener('click', (e) => { e.stopPropagation(); _switchVariant(msgElement, variants, currentIdx + 1); });
    nav.appendChild(numRight);

    // > button
    const nextBtn = document.createElement('button');
    nextBtn.className = 'variant-btn';
    nextBtn.textContent = '>';
    nextBtn.disabled = currentIdx === variants.length - 1;
    nextBtn.addEventListener('click', (e) => { e.stopPropagation(); _switchVariant(msgElement, variants, currentIdx + 1); });
    nav.appendChild(nextBtn);

    // Insert into the .role header
    const roleEl = msgElement.querySelector('.role');
    if (roleEl) {
      roleEl.appendChild(nav);
    } else {
      msgElement.appendChild(nav);
    }
  }

  function _switchVariant(msgElement, variants, newIdx) {
    if (newIdx < 0 || newIdx >= variants.length) return;
    const v = variants[newIdx];
    const body = msgElement.querySelector('.body');
    if (body) body.innerHTML = v.html;
    msgElement.dataset.raw = v.raw;
    msgElement.dataset.variantIndex = String(newIdx);
    if (window.hljs) {
      msgElement.querySelectorAll('pre code').forEach(block => window.hljs.highlightElement(block));
    }
    _renderVariantNav(msgElement, variants, newIdx);

    // Persist selected variant to server
    const sid = sessionModule.getCurrentSessionId();
    if (sid) {
      fetch(`${API_BASE}/api/session/${sid}/update-last-meta`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ metadata: { variantIndex: newIdx } })
      }).catch(e => console.warn('update-last-meta (variantIndex) failed:', e));
    }
  }

  export async function forkFrom(aiMsgElement) {
    const box = document.getElementById('chat-history');
    const allMsgs = Array.from(box.querySelectorAll('.msg'));
    const aiIndex = allMsgs.indexOf(aiMsgElement);
    if (aiIndex < 0) return;

    const sessionId = sessionModule.getCurrentSessionId();
    if (!sessionId) return;

    try {
      await _forkSessionAt(aiIndex + 1, '', aiMsgElement.dataset.dbId || '');
    } catch (err) {
      console.error('Fork failed:', err);
      if (uiModule) uiModule.showError('Fork failed: ' + err.message);
    }
  }

  /**
   * Check for pending/completed research after page refresh or session switch.
   * If research is still running, show a spinner and poll until done.
   * If research is done, fetch result and render it.
   */
  export async function checkPendingResearch(sessionId) {
    if (!sessionId) return;
    try {
      const res = await fetch(`${API_BASE}/api/research/status/${sessionId}`);
      if (!res.ok) {
        if (sessionModule && sessionModule.clearResearching) sessionModule.clearResearching(sessionId);
        return; // 404 = no research for this session
      }
      const data = await res.json();

      if (data.status === 'done') {
        // Fetch and render the completed result
        _notifyResearchComplete(sessionId, data.query || '');
        if (sessionModule && sessionModule.clearResearching) sessionModule.clearResearching(sessionId);
        const resultRes = await fetch(`${API_BASE}/api/research/result/${sessionId}`, { method: 'POST' });
        if (resultRes.ok) {
          const resultData = await resultRes.json();
          if (resultData.result) {
            // Skip if history already has a research message for this session
            if (document.querySelector(`#chat-history .msg-ai[data-research-session="${sessionId}"]`)) return;

            var srcBox = '';
            if (resultData.sources && resultData.sources.length > 0) {
              srcBox = _buildSourcesBox(resultData.sources, 'research');
            }
            var findingsBox = chatRenderer.buildFindingsBox(resultData.raw_findings);
            var cleanResult = resultData.result;
            // Build DOM directly to avoid double-processing through addMessage
            chatRenderer.hideWelcomeScreen();
            var _box = document.getElementById('chat-history');
            if (_box) {
              var _wrap = document.createElement('div');
              _wrap.className = 'msg msg-ai';
              _wrap.dataset.researchSession = sessionId;
              var _role = document.createElement('div');
              _role.className = 'role';
              var _meta = sessionModule.getSessions().find(function(s) { return s.id === sessionId; });
              _role.textContent = _shortModel(_meta?.model);
              _applyModelColor(_role, _meta?.model);
              _role.appendChild(chatRenderer.roleTimestamp());
              var _body = document.createElement('div');
              _body.className = 'body';
              _body.innerHTML = srcBox + markdownModule.processWithThinking(
                markdownModule.squashOutsideCode(cleanResult)
              ) + findingsBox;
              _wrap.dataset.raw = cleanResult;
              _wrap.appendChild(_role);
              _wrap.appendChild(_body);
              _wrap.appendChild(chatRenderer.createMsgFooter(_wrap));
              _appendViewReportLink(_wrap, sessionId);
              _box.appendChild(_wrap);
              if (window.hljs) _wrap.querySelectorAll('pre code').forEach(function(b) { window.hljs.highlightElement(b); });
              uiModule.scrollHistory();
            }
          }
        }
        return;
      }

      if (data.status !== 'running') return;

      // Don't show reconnect UI if we've already switched away
      if (sessionModule.getCurrentSessionId() !== sessionId) return;

      // Research is still running — show reconnect UI with spinner
      const box = document.getElementById('chat-history');
      if (!box) return;

      const holder = document.createElement('div');
      holder.className = 'msg msg-ai research-reconnect';
      holder.dataset.researchSession = sessionId;
      const roleTs = new Date().toLocaleTimeString([], {hour: '2-digit', minute:'2-digit'});
      const agentMeta = sessionModule.getSessions().find(s => s.id === sessionModule.getCurrentSessionId());
      const agentModelLabel = _shortModel(agentMeta?.model);
      holder.innerHTML = `<div class="role">${uiModule.esc(agentModelLabel)} <span class="role-timestamp">${roleTs}</span></div><div class="body"></div>`;
      _applyModelColor(holder.querySelector('.role'), agentMeta?.model);
      box.appendChild(holder);

      const bodyDiv = holder.querySelector('.body');
      const spinner = spinnerModule.create('Reconnecting to research...', 'right');
      bodyDiv.appendChild(spinner.createElement());
      spinner.start();

      // Update spinner with current progress if available
      function updateSpinnerFromProgress(progress) {
        if (!progress || !progress.phase) return;
        const rp = progress;
        if (rp.phase === 'probing') {
          spinner.updateMessage(`Verifying model: ${rp.model || '?'}`);
        } else if (rp.phase === 'planning') {
          spinner.updateMessage('Analyzing question & planning research strategy');
        } else if (rp.phase === 'searching') {
          const q = rp.queries ? `${rp.queries} queries` : '';
          const s = rp.total_sources ? ` · ${rp.total_sources} sources` : '';
          spinner.updateMessage(`Round ${rp.round || '?'}: Searching${q ? ' (' + q + ')' : ''}${s}`);
        } else if (rp.phase === 'reading') {
          spinner.updateMessage(rp.title ? `Reading: ${rp.title}` : `Round ${rp.round || '?'}: Reading ${rp.new_sources || ''} pages · ${rp.total_sources || 0} sources total`);
        } else if (rp.phase === 'analyzing') {
          spinner.updateMessage(`Round ${rp.round || '?'}: Analyzing ${rp.total_findings || 0} findings`);
        } else if (rp.phase === 'writing') {
          spinner.updateMessage(`Writing report · ${rp.total_sources || 0} sources`);
        }
      }

      updateSpinnerFromProgress(data.progress);
      _researchingStreamIds.add(sessionId);
      if (sessionModule && sessionModule.markResearching) sessionModule.markResearching(sessionId);

      // Restore research timer from started_at
      if (data.started_at && spinner && spinner.element) {
        _researchStartTime = data.started_at * 1000;
        _researchAvgDuration = data.avg_duration || null;
        _researchTimerEl = document.createElement('div');
        _researchTimerEl.className = 'research-timer';
        _researchTimerEl.style.cssText = 'font-size:0.8em; opacity:0.6; margin-top:4px; font-family:monospace;';
        spinner.element.parentNode.insertBefore(_researchTimerEl, spinner.element.nextSibling);
        _researchTimerInterval = setInterval(() => {
          if (!_researchTimerEl) return;
          var elapsed = Math.floor((Date.now() - _researchStartTime) / 1000);
          var mm = String(Math.floor(elapsed / 60)).padStart(2, '0');
          var ss = String(elapsed % 60).padStart(2, '0');
          var txt = mm + ':' + ss;
          if (_researchAvgDuration) {
            var avgM = String(Math.floor(_researchAvgDuration / 60)).padStart(2, '0');
            var avgS = String(Math.round(_researchAvgDuration % 60)).padStart(2, '0');
            txt += ' / avg ' + avgM + ':' + avgS;
          }
          _researchTimerEl.textContent = txt;
        }, 1000);
        // Reconnect synapse — seed it with whatever progress is already known
        try {
          _researchSynapse = createResearchSynapse(spinner.element.parentNode, {
            query: data.query || '',
            startedAt: _researchStartTime,
          });
          if (_researchSynapse.element && _researchTimerEl) {
            spinner.element.parentNode.insertBefore(_researchSynapse.element, _researchTimerEl);
          }
          if (data.progress) {
            _researchSynapse.setPhase(data.progress.phase, data.progress);
            if (typeof data.progress.round === 'number') _researchSynapse.setRound(data.progress.round);
            if (typeof data.progress.total_sources === 'number') _researchSynapse.setSourceCount(data.progress.total_sources);
          }
        } catch (e) { console.warn('synapse reconnect failed', e); }
      }

      // Poll for completion
      const pollInterval = setInterval(async () => {
        // Stop polling if user switched to a different session
        if (sessionModule.getCurrentSessionId() !== sessionId) {
          clearInterval(pollInterval);
          spinner.destroy();
          _clearResearchTimer();
          if (holder.parentNode) holder.remove();
          _researchingStreamIds.delete(sessionId);
          if (_researchingStreamIds.size === 0) {
            var _rToggleP = document.getElementById('research-toggle-btn');
            if (_rToggleP) _rToggleP.classList.remove('research-running');
          }
          return;
        }
        try {
          const pollRes = await fetch(`${API_BASE}/api/research/status/${sessionId}`);
          if (!pollRes.ok) {
            clearInterval(pollInterval);
            spinner.destroy();
            _clearResearchTimer();
            _researchingStreamIds.delete(sessionId);
            if (sessionModule && sessionModule.clearResearching) sessionModule.clearResearching(sessionId);
            return;
          }
          const pollData = await pollRes.json();
          updateSpinnerFromProgress(pollData.progress);
          if (_researchSynapse && pollData.progress) {
            _researchSynapse.setPhase(pollData.progress.phase, pollData.progress);
            if (typeof pollData.progress.round === 'number') _researchSynapse.setRound(pollData.progress.round);
            if (typeof pollData.progress.total_sources === 'number') _researchSynapse.setSourceCount(pollData.progress.total_sources);
          }

          if (pollData.status !== 'running') {
            clearInterval(pollInterval);
            spinner.destroy();
            _clearResearchTimer();
            _researchingStreamIds.delete(sessionId);
            if (sessionModule && sessionModule.clearResearching) sessionModule.clearResearching(sessionId);

            if (pollData.status === 'done') {
              _notifyResearchComplete(sessionId, data.query || '');
              const rRes = await fetch(`${API_BASE}/api/research/result/${sessionId}`, { method: 'POST' });
              if (rRes.ok) {
                const rData = await rRes.json();
                if (rData.result) {
                  var srcHtml = '';
                  if (rData.sources && rData.sources.length > 0) {
                    srcHtml = _buildSourcesBox(rData.sources, 'research');
                  }
                  var findingsHtml = chatRenderer.buildFindingsBox(rData.raw_findings);
                  bodyDiv.innerHTML = srcHtml + markdownModule.processWithThinking(
                    markdownModule.squashOutsideCode(rData.result)
                  ) + findingsHtml;
                  holder.dataset.raw = rData.result;
                  _appendViewReportLink(holder, sessionId);
                  if (window.hljs) {
                    holder.querySelectorAll('pre code').forEach(b => window.hljs.highlightElement(b));
                  }
                }
              }
            } else {
              bodyDiv.innerHTML = '<i style="color: var(--color-error);">[Research ' + pollData.status + ']</i>';
            }
          }
        } catch (e) {
          console.error('Research poll error:', e);
        }
      }, 2000);
    } catch (e) {
      // No research pending, that's fine
    }
  }

  /** Set a display override for the next user message bubble */
  export function setDisplayOverride(text) {
    _displayOverride = text;
  }

  /** Hide the user bubble for the next submit (e.g. continue after stop) */
  export function setHideUserBubble() {
    _hideUserBubble = true;
  }

  /** Set the AI element to merge with the next streamed response (continue after stop) */
  export function setPendingContinue(el) {
    _pendingContinue = el;
  }

  /**
   * Delete an AI message and its preceding user message from the conversation.
   */
  export async function deleteMessage(msgElement) {
    if (uiModule && uiModule.styledConfirm) {
      const ok = await uiModule.styledConfirm('Delete this message?', {
        confirmText: 'Delete',
        cancelText: 'Cancel',
        danger: true,
      });
      if (!ok) return;
    }

    const box = document.getElementById('chat-history');
    const allMsgs = Array.from(box.querySelectorAll('.msg'));
    const clickedIndex = allMsgs.indexOf(msgElement);
    if (clickedIndex < 0) return;

    // No early-out on a missing session: an output shown before any model was
    // selected (issue #1428) has no session/persisted rows, but its "x" must
    // still remove it. We only need the session id for the server-side delete
    // below; without one we fall back to removing the DOM.
    const sessionId = sessionModule.getCurrentSessionId();

    const clickedIsUser = msgElement.classList.contains('msg-user');

    // Find the user+AI pair
    let userIndex = -1;
    let aiIndex = -1;
    if (clickedIsUser) {
      userIndex = clickedIndex;
      // Find the following AI message
      for (let i = clickedIndex + 1; i < allMsgs.length; i++) {
        if (allMsgs[i].classList.contains('msg-ai') && !allMsgs[i].classList.contains('msg-continuation')) {
          aiIndex = i;
          break;
        }
        if (allMsgs[i].classList.contains('msg-user')) break; // next user msg, no AI response
      }
    } else {
      // If clicked on a continuation, walk back to the main AI message
      let mainAiIndex = clickedIndex;
      if (allMsgs[mainAiIndex].classList.contains('msg-continuation')) {
        for (let i = mainAiIndex - 1; i >= 0; i--) {
          if (allMsgs[i].classList.contains('msg-ai') && !allMsgs[i].classList.contains('msg-continuation')) {
            mainAiIndex = i;
            break;
          }
        }
      }
      aiIndex = mainAiIndex;
      // Find the preceding user message
      for (let i = aiIndex - 1; i >= 0; i--) {
        if (allMsgs[i].classList.contains('msg-user')) {
          userIndex = i;
          break;
        }
      }
    }

    // Collect DB message IDs and DOM elements to remove
    const msgIds = [];
    const domToRemove = [];

    // Add the user message if found
    if (userIndex >= 0) {
      domToRemove.push(allMsgs[userIndex]);
      const uid = allMsgs[userIndex].dataset.dbId;
      if (uid) msgIds.push(uid);
    }

    // Add the AI message if found
    if (aiIndex >= 0) {
      domToRemove.push(allMsgs[aiIndex]);
      const aid = allMsgs[aiIndex].dataset.dbId;
      if (aid) msgIds.push(aid);

      const aiEl = allMsgs[aiIndex];
      // Also remove agent-thread elements BETWEEN user and AI
      if (userIndex >= 0) {
        let between = allMsgs[userIndex].nextElementSibling;
        while (between && between !== aiEl) {
          domToRemove.push(between);
          between = between.nextElementSibling;
        }
      }
      // Walk forward from the AI element to remove continuations and tool bubbles
      let sibling = aiEl.nextElementSibling;
      while (sibling) {
        if (sibling.classList.contains('msg-user') ||
            (sibling.classList.contains('msg-ai') && !sibling.classList.contains('msg-continuation'))) {
          break;
        }
        domToRemove.push(sibling);
        sibling = sibling.nextElementSibling;
      }
    }

    if (!msgIds.length || !sessionId) {
      // No persisted rows to delete (no DB IDs, or no session at all — e.g. an
      // error output shown before a model was selected, #1428). Just remove the
      // DOM so the "x" works regardless.
      domToRemove.forEach(el => el.remove());
      if (uiModule) uiModule.showToast('Message deleted');
      return;
    }

    try {
      const res = await fetch(`${API_BASE}/api/session/${sessionId}/delete-messages`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ msg_ids: msgIds })
      });
      if (!res.ok) throw new Error('Server error ' + res.status);
      domToRemove.forEach(el => el.remove());
      if (uiModule) uiModule.showToast('Message deleted');
    } catch (err) {
      console.error('Delete failed:', err);
      if (uiModule) uiModule.showError('Delete failed: ' + err.message);
    }
  }

  /**
   * Edit an AI message inline. Makes the body contentEditable, saves to DB on confirm.
   */
  export async function editAIMessage(msgElement) {
    const body = msgElement.querySelector('.body');
    if (!body) return;

    const isEditing = body.contentEditable === 'true' || body.contentEditable === 'plaintext-only';
    if (isEditing) return; // already editing

    const originalRaw = msgElement.dataset.raw || body.textContent || '';

    // Create editable textarea overlay
    const textarea = document.createElement('textarea');
    textarea.className = 'msg-edit-textarea';
    textarea.value = originalRaw;
    textarea.style.width = '100%';
    textarea.style.minHeight = Math.max(100, body.offsetHeight) + 'px';
    body.style.display = 'none';
    body.parentNode.insertBefore(textarea, body.nextSibling);
    textarea.focus();

    // Add save/cancel bar
    const bar = document.createElement('div');
    bar.className = 'msg-edit-bar';
    const saveBtn = document.createElement('button');
    saveBtn.className = 'msg-edit-save';
    saveBtn.textContent = 'Save';
    const cancelBtn = document.createElement('button');
    cancelBtn.className = 'msg-edit-cancel';
    cancelBtn.textContent = 'Cancel';
    bar.appendChild(saveBtn);
    bar.appendChild(cancelBtn);
    textarea.parentNode.insertBefore(bar, textarea.nextSibling);

    function cleanup() {
      _setPendingMessageEdit(null);
      textarea.remove();
      bar.remove();
      body.style.display = '';
    }

    cancelBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      cleanup();
    });

    saveBtn.addEventListener('click', async (e) => {
      e.stopPropagation();
      const newContent = textarea.value;
      if (newContent === originalRaw) { cleanup(); return; }

      const msgId = msgElement.dataset.dbId;
      if (!msgId) { if (uiModule) uiModule.showError('Cannot edit: message ID not found'); cleanup(); return; }

      const sessionId = sessionModule.getCurrentSessionId();
      if (!sessionId) { cleanup(); return; }

      try {
        const res = await fetch(`${API_BASE}/api/session/${sessionId}/edit-message`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ msg_id: msgId, content: newContent }),
        });
        if (!res.ok) throw new Error('Server error ' + res.status);

        // Re-render body with markdown
        markdownModule.replaceWithProcessedMarkdown(
          body,
          markdownModule.squashOutsideCode(newContent),
        );
        msgElement.dataset.raw = newContent;

        // Add edited indicator if not already present
        if (!msgElement.querySelector('.edited-indicator')) {
          const indicator = document.createElement('div');
          indicator.className = 'edited-indicator';
          indicator.textContent = '[Message edited]';
          body.parentNode.insertBefore(indicator, body.nextSibling);
        }

        cleanup();
        if (uiModule) uiModule.showToast('Message edited');
      } catch (err) {
        console.error('Edit failed:', err);
        if (uiModule) uiModule.showError('Edit failed: ' + err.message);
      }
    });

    _setPendingMessageEdit(() => saveBtn.click());
  }

  /**
   * Rewrite the AI's last response with a specific instruction.
   * Uses the lightweight /api/rewrite endpoint — no tools, no agent loop.
   * Just rewrites the text of the last AI bubble.
   */
  export async function rewriteWith(aiMsgElement, instruction) {
    const sessionId = sessionModule.getCurrentSessionId();
    if (!sessionId) return;

    // Get the original text from the AI bubble
    const oldRaw = aiMsgElement.dataset.raw || aiMsgElement.querySelector('.body')?.textContent || '';
    const oldHtml = aiMsgElement.querySelector('.body')?.innerHTML || '';

    if (!oldRaw.trim()) {
      if (uiModule) uiModule.showError('No text to rewrite');
      return;
    }

    // Save current response as a variant
    let variants = [];
    try { variants = JSON.parse(aiMsgElement.dataset.variants || '[]'); } catch(_) {}
    if (variants.length === 0) {
      variants.push({ raw: oldRaw, html: oldHtml, label: 'original' });
    }

    // Determine label from instruction
    let varLabel = 'rewrite';
    if (instruction.includes('shorter')) varLabel = 'shorter';
    else if (instruction.includes('simpler')) varLabel = 'simpler';

    // Clear the bubble and show a whirlpool spinner while we wait for the
    // rewrite (replaces the old "Rewriting..." text).
    const bodyEl = aiMsgElement.querySelector('.body');
    let _rwSpin = null;
    if (bodyEl) {
      bodyEl.innerHTML = '';
      _rwSpin = spinnerModule.createWhirlpool(18);
      _rwSpin.element.style.margin = '4px 0';
      bodyEl.appendChild(_rwSpin.element);
    }
    // Stop + detach the spinner (called once real content starts rendering, and
    // on the failure path so it never spins forever).
    const _killRwSpin = () => { if (_rwSpin) { try { _rwSpin.destroy(); } catch (_) {} _rwSpin = null; } };

    try {
      const res = await fetch(`${API_BASE}/api/rewrite`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          session_id: sessionId,
          original_text: oldRaw,
          instruction: instruction,
        }),
      });

      if (!res.ok) {
        throw new Error(`HTTP ${res.status}`);
      }

      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buffer = '';
      let newText = '';

      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        const lines = buffer.split('\n');
        buffer = lines.pop() || '';

        for (const line of lines) {
          if (!line.startsWith('data: ')) continue;
          const payload = line.slice(6).trim();
          if (payload === '[DONE]') continue;
          try {
            const data = JSON.parse(payload);
            // The endpoint streams `event: error\ndata: {error,status}` on
            // failure — surface it instead of silently hanging on "Rewriting…".
            if (data.error) {
              throw new Error(data.error || ('HTTP ' + (data.status || 500)));
            }
            // Reasoning tokens (vLLM --reasoning-parser: Qwen3 / DeepSeek-R1)
            // arrive as separate {delta, thinking:true} chunks. They are NOT
            // the rewrite — fold them away so they don't pollute the result.
            if (data.thinking) continue;
            if (data.delta) {
              newText += data.delta;
              _killRwSpin();
              if (bodyEl) {
                bodyEl.innerHTML = markdownModule.processWithThinking(
                  markdownModule.squashOutsideCode(newText)
                );
              }
            }
          } catch (e) {
            if (e instanceof Error && e.message) throw e;  // re-throw real errors
            /* ignore JSON parse noise */
          }
        }
      }

      // Strip any thinking markup from the answer. A reasoning model may emit
      // an inline <think>…</think> block, a bare </think> (no opener), or — when
      // its reasoning came via reasoning_content — a stray leading <think> that
      // never closes (so it would otherwise hide the whole answer). Peel all of
      // those off so what's left is just the rewritten text.
      const _stripThink = (t) => {
        t = markdownModule.normalizeThinkingMarkup(t || '');
        t = t.replace(/<(?:think(?:ing)?|thought)(?:\s+[^>]*)?>[\s\S]*?<\/(?:think(?:ing)?|thought)>/gi, '');   // complete blocks
        if (/<\/(?:think(?:ing)?|thought)>/i.test(t)) t = t.replace(/^[\s\S]*?<\/(?:think(?:ing)?|thought)>/i, '');  // reasoning w/o opener
        return t.replace(/<\/?(?:think(?:ing)?|thought)(?:\s+[^>]*)?>/gi, '').trim();        // any orphan tag
      };
      newText = _stripThink(newText);

      // Nothing left after stripping (or an empty stream) → real failure, not a
      // blank bubble.
      if (!newText.trim()) {
        throw new Error('model returned no rewritten text');
      }

      // Update the element's raw text
      if (newText) {
        aiMsgElement.dataset.raw = newText;
        // Final render with proper markdown
        if (bodyEl) {
          bodyEl.innerHTML = markdownModule.processWithThinking(
            markdownModule.squashOutsideCode(newText)
          );
        }

        // Save the new response as a variant
        variants.push({ raw: newText, html: bodyEl ? bodyEl.innerHTML : '', label: varLabel });
        aiMsgElement.dataset.variants = JSON.stringify(variants);
        aiMsgElement.dataset.variantIndex = String(variants.length - 1);

        // Persist variant metadata to server
        try {
          await fetch(`${API_BASE}/api/session/${sessionId}/update-last-meta`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ metadata: { variants: variants, variantIndex: variants.length - 1 } }),
          });
        } catch (_) {}

        // Re-render variant navigation
        _renderVariantNav(aiMsgElement, variants, variants.length - 1);
      }

      if (uiModule) uiModule.scrollHistory();

    } catch (err) {
      console.error('Rewrite failed:', err);
      _killRwSpin();
      // Restore original content on failure
      if (bodyEl) bodyEl.innerHTML = oldHtml;
      if (uiModule) uiModule.showError('Rewrite failed: ' + err.message);
    }
  }

  /**
   * Continue the AI's response from where it left off.
   */
  export async function continueFrom(aiMsgElement) {
    const sessionId = sessionModule.getCurrentSessionId();
    if (!sessionId) return;

    const messageInput = uiModule.el('message');
    if (messageInput) {
      messageInput.value = 'Continue from where you left off.';
      const submitBtn = document.querySelector('.send-btn');
      if (submitBtn) submitBtn.click();
    }
  }

  // Open a chat attachment in the right place: images → Gallery editor; PDFs &
  // text/code/markdown → Documents viewer; anything else → raw file. A given
  // upload's imported document is reused (cached by upload id) so clicking it
  // again re-opens the same doc instead of making duplicates.
  const _attachDocCache = new Map();  // upload id -> doc id
  function _attachLang(name) {
    const m = (name || '').toLowerCase().match(/\.([a-z0-9]+)$/);
    const ext = m ? m[1] : '';
    const map = { md:'markdown', markdown:'markdown', js:'javascript', ts:'typescript',
      jsx:'javascript', tsx:'typescript', py:'python', rb:'ruby', go:'go', rs:'rust',
      java:'java', c:'c', cpp:'cpp', h:'c', hpp:'cpp', cs:'csharp', php:'php', html:'html',
      htm:'html', css:'css', scss:'scss', json:'json', yaml:'yaml', yml:'yaml', sh:'bash',
      bash:'bash', sql:'sql', csv:'csv', xml:'xml' };
    return map[ext] || '';
  }
  async function openAttachment(att, isImage) {
    if (!att || !att.id) return;
    const id = att.id, name = att.name || '', mime = att.mime || '';
    const url = `${API_BASE}/api/upload/${id}`;

    // Images → Gallery editor.
    if (isImage) {
      try {
        const gx = await loadPanel('editor');
        if (gx.openEditor) { gx.openEditor(url, id, null, name); return; }
      } catch (e) { console.warn('gallery open failed', e); }
      window.open(url, '_blank');
      return;
    }

    const isPdf = mime === 'application/pdf' || /\.pdf$/i.test(name);
    const TEXT_EXT = /\.(txt|md|markdown|js|ts|jsx|tsx|py|rb|go|rs|java|c|cpp|h|hpp|cs|php|html?|css|scss|sass|less|json|ya?ml|toml|ini|conf|env|sh|bash|sql|csv|tsv|xml|log|vue|svelte)$/i;
    const isTextDoc = TEXT_EXT.test(name) || /^text\//.test(mime);
    if (!isPdf && !isTextDoc) { window.open(url, '_blank'); return; }  // binary/unknown → raw

    // Reuse the doc we already imported for this upload, if it still loads.
    const cached = _attachDocCache.get(id);
    if (cached) {
      try {
        documentModule.openPanel && documentModule.openPanel();
        await documentModule.loadDocument(cached);
        return;
      } catch (_) { _attachDocCache.delete(id); }
    }

    // Need a session to attach the doc to (bare-session fallback, same as compose).
    let sid = '';
    try { sid = sessionModule.getCurrentSessionId() || ''; } catch (_) {}
    if (!sid) {
      try {
        const _fd = new FormData();
        _fd.append('name', name || 'Attachment');
        _fd.append('skip_validation', 'true');
        const r = await fetch(`${API_BASE}/api/session`, { method: 'POST', body: _fd, credentials: 'same-origin' });
        if (r.ok) { const d = await r.json(); if (d && d.id) { sid = d.id; if (sessionModule.loadSessions) await sessionModule.loadSessions(); } }
      } catch (_) {}
    }

    try {
      let doc;
      if (isPdf) {
        // import-pdf wants a fresh file upload — re-fetch the stored blob and post it.
        const blob = await (await fetch(url)).blob();
        const fd = new FormData();
        fd.append('file', blob, name || 'document.pdf');
        if (sid) fd.append('session_id', sid);
        const res = await fetch(`${API_BASE}/api/documents/import-pdf`, { method: 'POST', body: fd, credentials: 'same-origin' });
        if (!res.ok) throw new Error('import-pdf ' + res.status);
        doc = await res.json();
      } else {
        const text = await (await fetch(url)).text();
        const res = await fetch(`${API_BASE}/api/document`, {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ session_id: sid || null, title: name.replace(/\.[^.]+$/, '') || 'Document', content: text, language: _attachLang(name) }),
        });
        if (!res.ok) throw new Error('document ' + res.status);
        doc = await res.json();
      }
      if (doc && doc.id) {
        _attachDocCache.set(id, doc.id);
        documentModule.openPanel && documentModule.openPanel();
        if (documentModule.injectFreshDoc) documentModule.injectFreshDoc(doc);
        else await documentModule.loadDocument(doc.id);
      }
    } catch (e) {
      console.error('open attachment as document failed', e);
      import('./ui.js?v=20261221smoothscroll1').then(m => m.showError && m.showError('Could not open attachment')).catch(() => {});
      window.open(url, '_blank');  // fallback so the file is still reachable
    }
  }

  // Public API
  const chatModule = {
    init,
    initListeners,
    openAttachment,
    addMessage: chatRenderer.addMessage,
    displayMetrics: chatRenderer.displayMetrics,
    handleChatSubmit,
    sendAgentPrompt,
    abortCurrentRequest,
    detachCurrentStream,
    checkBackgroundStream,
    resumeStream,
    hideWelcomeScreen: chatRenderer.hideWelcomeScreen,
    showWelcomeScreen: chatRenderer.showWelcomeScreen,
    checkPendingResearch,
    getImageCost: chatRenderer.getImageCost,
    setDisplayOverride,
    setHideUserBubble,
    setPendingContinue,
    regenerateFrom,
    forkFrom,
    editUserMessage,
    editAIMessage,
    resendUserMessage,
    deleteMessage,
    rewriteWith,
    continueFrom,
    _appendViewReportLink,
    hasActiveStream,
    openContextSettings: async () => {
      const pill = document.getElementById('chat-context-pill');
      if (pill && !pill.hidden) {
        pill.click();
        return true;
      }
      const sm = _liveSessionModule();
      if (sm?.hasPendingChat?.() && sm?.materializePendingSession) {
        try {
          const materialized = await sm.materializePendingSession();
          if (materialized) {
            await refreshChatContextHeader('open-context-settings');
            if (pill && !pill.hidden) {
              pill.click();
              return true;
            }
          }
        } catch (_) {}
      }
      return false;
    },
  };

  // Single delegated handler for tool-call fold/expand. One listener on
  // document.body covers every .agent-thread-node — running, completed,
  // streaming, history-rendered, compare-mode, all of them. Re-attaching
  // per-node listeners on every innerHTML rewrite was the source of the
  // "needs many clicks" bug.
  if (!window.__odysseus_thread_click_bound) {
    document.addEventListener('click', (e) => {
      const openLive = e.target && e.target.closest ? e.target.closest('.private-browser-preview-open') : null;
      if (openLive) {
        const preview = openLive.closest('.private-browser-preview');
        const url = preview && preview.dataset ? String(preview.dataset.browserUrl || '') : '';
        e.preventDefault();
        e.stopImmediatePropagation();
        import('./liveBrowser.js?v=20261220linknewtab1').then((m) => m.openPrivateBrowser(url)).catch(() => {});
        return;
      }
      const frame = e.target && e.target.closest ? e.target.closest('.private-browser-preview-frame') : null;
      if (frame && frame.querySelector('.private-browser-preview-img[src]')) {
        const preview = frame.closest('.private-browser-preview');
        const url = preview && preview.dataset ? String(preview.dataset.browserUrl || '') : '';
        e.preventDefault();
        e.stopImmediatePropagation();
        if (url) import('./liveBrowser.js?v=20261220linknewtab1').then((m) => m.openPrivateBrowser(url)).catch(() => {});
        return;
      }
      const target = e.target && e.target.closest ? e.target.closest('.private-browser-preview-fold, .private-browser-preview-header') : null;
      if (!target) return;
      const preview = target.closest('.private-browser-preview');
      const url = preview && preview.dataset ? String(preview.dataset.browserUrl || '') : '';
      e.preventDefault();
      e.stopImmediatePropagation();
      if (url) window.open(url, '_blank', 'noopener,noreferrer');
    }, true);
	    document.body.addEventListener('click', (e) => {
	      const browserFold = e.target.closest('.private-browser-preview-fold');
	      const browserHeader = e.target.closest('.private-browser-preview-header');
      if (browserFold || browserHeader) {
        e.preventDefault();
        e.stopPropagation();
        const preview = (browserFold || browserHeader).closest('.private-browser-preview');
        if (preview) {
          preview.classList.toggle('folded');
          const foldButton = preview.querySelector('.private-browser-preview-fold');
          if (foldButton) {
            foldButton.textContent = preview.classList.contains('folded') ? '+' : '×';
            foldButton.title = preview.classList.contains('folded') ? 'Unfold browser preview' : 'Fold browser preview';
            foldButton.setAttribute('aria-label', foldButton.title);
          }
        }
        return;
      }
      const header = e.target.closest('.agent-thread-header');
      if (!header) return;
      if (e.target.closest('.agent-thread-header-link')) return;
      const node = header.closest('.agent-thread-node');
      if (!node) return;
      if (node.classList.contains('browser-preview-node')) return;
      const opened = node.classList.toggle('open');
      if (opened) {
        // Expanding the final tool trace can push a pending ask_user card below
        // the viewport.  Keep that immediately-adjacent prompt visible.
        const thread = node.closest('.agent-thread');
        const pendingCard = thread?.nextElementSibling;
        if (pendingCard?.classList.contains('ask-user-card')) {
          requestAnimationFrame(() => pendingCard.scrollIntoView({ behavior: 'smooth', block: 'nearest' }));
        }
      }
    });
    window.__odysseus_thread_click_bound = true;
  }

  export default chatModule;
  window.chatModule = chatModule;
