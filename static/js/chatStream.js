// static/js/chatStream.js
// SSE event handlers extracted from chat.js handleChatSubmit
// Handles: ui_control events, background stream management

import uiModule from './ui.js?v=20261231release104';
import Storage from './storage.js';
import themeModule from './theme.js?v=20261231release104';
import sessionModule from './sessions.js';
import documentModule from './document.js?v=20261231release104';

// Tool approvals are control-plane submits for the current chat. chat.js
// deliberately leaves the composer untouched, then programmatically clicks the
// shared send button after it records the sealed approval id/decision. That
// button is polymorphic: with an empty composer it can mean New chat or Record
// voice instead of Send. Intercept only the programmatic approval click and
// route it through the form submit path, which already reaches chat.js directly.
document.addEventListener('odysseus:tool-approval', () => {
  const sendButton = document.querySelector('.send-btn');
  const chatForm = document.getElementById('chat-form');
  if (!sendButton || !chatForm) return;

  const interceptApprovalClick = (event) => {
    // A real user click must retain the normal send/new-chat behavior.
    if (event.isTrusted) return;
    sendButton.removeEventListener('click', interceptApprovalClick, true);
    event.preventDefault();
    event.stopImmediatePropagation();
    if (chatForm.requestSubmit) chatForm.requestSubmit();
    else chatForm.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
  };

  sendButton.addEventListener('click', interceptApprovalClick, true);
  // Fail-safe cleanup if the approval continuation never reaches its deferred
  // synthetic click (for example because the surrounding view is torn down).
  setTimeout(() => {
    sendButton.removeEventListener('click', interceptApprovalClick, true);
  }, 60000);
}, true);

/**
 * Handle a ui_control SSE event — AI-driven UI manipulation.
 * Extracted from the duplicated ui_control + tool_output.ui_event handlers.
 */
export function handleUIControl(uiData) {
  var uiEvent = uiData.ui_event || uiData;
  var esc = uiModule.esc;

  try {
    if (uiEvent === 'toggle' || uiData.ui_event === 'toggle') {
      var toggleMap = {
        web: 'web-toggle', bash: 'bash-toggle', rag: 'rag-toggle',
        research: 'research-toggle', incognito: 'incognito-toggle',
      };
      var btnMap = {
        web: 'web-toggle-btn', bash: 'bash-toggle-btn', rag: 'rag-indicator-btn',
      };
      var chkId = toggleMap[uiData.toggle_name];
      var btnId = btnMap[uiData.toggle_name];
      if (uiData.toggle_name === 'rag' && window._syncRagIndicator) {
        window._syncRagIndicator(!!uiData.state);
      } else {
        if (chkId) {
          var chk = document.getElementById(chkId);
          if (chk) chk.checked = !!uiData.state;
        }
        if (btnId) {
          var btn = document.getElementById(btnId);
          if (btn) btn.classList.toggle('active', !!uiData.state);
        }
      }
      var ts = Storage.getJSON(Storage.KEYS.TOGGLES, {});
      ts[uiData.toggle_name] = !!uiData.state;
      Storage.setJSON(Storage.KEYS.TOGGLES, ts);

    } else if (uiEvent === 'set_mode' || uiData.ui_event === 'set_mode') {
      var modeVal = uiData.mode;
      var agentBtn = document.getElementById('mode-agent-btn');
      var chatBtn = document.getElementById('mode-chat-btn');
      if (agentBtn && chatBtn) {
        agentBtn.classList.toggle('active', modeVal === 'agent');
        chatBtn.classList.toggle('active', modeVal !== 'agent');
      }
      var ts2 = Storage.getJSON(Storage.KEYS.TOGGLES, {});
      ts2.mode = modeVal;
      Storage.setJSON(Storage.KEYS.TOGGLES, ts2);
      document.querySelectorAll('[data-mode-tool]').forEach(function(b) {
        b.style.display = modeVal === 'agent' ? '' : 'none';
      });

    } else if (uiEvent === 'switch_model' || uiData.ui_event === 'switch_model') {
      var modelDisplay = document.querySelector('.current-model-name, #current-model');
      if (modelDisplay) modelDisplay.textContent = uiData.model;

    } else if (uiEvent === 'set_theme' || uiData.ui_event === 'set_theme') {
      var tm = themeModule;
      if (tm && tm.THEMES && tm.applyColors && tm.save) {
        var themeName = uiData.theme_name;
        if (themeName === 'chatgpt') themeName = 'gpt';  // renamed preset
        var customThemes = tm.getCustomThemes ? tm.getCustomThemes() : {};
        var hasPreset = Object.prototype.hasOwnProperty.call(tm.THEMES, themeName);
        var hasCustom = Object.prototype.hasOwnProperty.call(customThemes, themeName);
        var colors = hasPreset
          ? tm.THEMES[themeName]
          : (hasCustom ? Object.assign({}, tm.THEMES.dark, customThemes[themeName]) : null);
        if (colors) {
          tm.applyColors(colors);
          tm.save(themeName, colors);
          ['themeGrid', 'themeUserGrid'].forEach(function(gridId) {
            var g = document.getElementById(gridId);
            if (!g) return;
            g.querySelectorAll('.theme-swatch').forEach(function(s) { s.classList.remove('active'); });
            var sw = Array.from(g.querySelectorAll('.theme-swatch')).find(function(s) {
              return s.dataset.theme === themeName;
            });
            if (sw) sw.classList.add('active');
          });
        }
      }

    } else if (uiEvent === 'create_theme' || uiData.ui_event === 'create_theme') {
      var tm2 = themeModule;
      if (tm2 && tm2.applyColors && tm2.save) {
        var colors2 = uiData.colors;
        var name = uiData.theme_name || 'custom';
        if (colors2) {
          var bg = uiData.bg || null;
          var opts = {};
          if (bg) {
            if (bg.pattern) opts.bgPattern = bg.pattern;
            if (bg.effectColor) opts.bgEffectColor = bg.effectColor;
            if (bg.effectIntensity != null) opts.bgEffectIntensity = bg.effectIntensity;
            if (bg.effectSize != null) opts.bgEffectSize = bg.effectSize;
            if (bg.effectSpeed != null) opts.bgEffectSpeed = bg.effectSpeed;
            if (bg.frosted != null) opts.frosted = bg.frosted;
          }
          var saveStatus = tm2.saveCustomTheme
            ? tm2.saveCustomTheme(name, colors2, Object.keys(opts).length ? opts : undefined)
            : 'invalid';
          if (saveStatus === 'ok') {
            tm2.applyColors(colors2);
            tm2.save(name, colors2, Object.keys(opts).length ? opts : undefined);
            if (bg) {
              if (bg.pattern && tm2.applyBgPattern) tm2.applyBgPattern(bg.pattern);
              if (bg.effectColor && tm2.applyBgEffectColor) tm2.applyBgEffectColor(bg.effectColor);
              if (bg.effectIntensity != null && tm2.applyBgEffectIntensity) tm2.applyBgEffectIntensity(bg.effectIntensity);
              if (bg.effectSize != null && tm2.applyBgEffectSize) tm2.applyBgEffectSize(bg.effectSize);
              if (bg.effectSpeed != null && tm2.applyBgEffectSpeed) tm2.applyBgEffectSpeed(bg.effectSpeed);
              if (bg.frosted != null && tm2.applyFrostedGlass) tm2.applyFrostedGlass(bg.frosted);
            }
          }
        }
      }

    } else if (uiEvent === 'highlight' || uiData.ui_event === 'highlight') {
      document.querySelectorAll('.odysseus-highlight').forEach(function(e) { e.classList.remove('odysseus-highlight'); });
      document.querySelectorAll('.odysseus-hl-label').forEach(function(e) { e.remove(); });
      var target = null;
      try {
        target = document.querySelector(uiData.selector);
      } catch (_) {
        target = null;
      }
      if (target) {
        target.classList.add('odysseus-highlight');
        target.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        if (uiData.label) {
          var lbl = document.createElement('div');
          lbl.className = 'odysseus-hl-label';
          lbl.textContent = uiData.label;
          if (!target.style.position) target.style.position = 'relative';
          target.appendChild(lbl);
        }
      }

    } else if (uiEvent === 'clear_highlight' || uiData.ui_event === 'clear_highlight') {
      document.querySelectorAll('.odysseus-highlight').forEach(function(e) { e.classList.remove('odysseus-highlight'); });
      document.querySelectorAll('.odysseus-hl-label').forEach(function(e) { e.remove(); });

    } else if (uiEvent === 'research_started' || uiData.ui_event === 'research_started') {
      // Agent kicked off deep research — adopt the session into the
      // sidebar immediately so the user sees it without waiting for
      // the 12s active-poll.
      var rsid = uiData.research_session_id || uiData.session_id;
      if (rsid) {
        import('./research/jobs.js?v=20260910researcherrorpersist1').then(function(mod) {
          var fn = mod.adoptSession || (mod.default && mod.default.adoptSession);
          if (fn) fn(rsid);
        }).catch(function(){});
        // The clickable "Open in Deep Research" link is now emitted by the
        // agent loop as a `#research-<id>` markdown anchor in the assistant's
        // response text — it renders as a regular clickable chat link AND
        // persists across refresh (saved with the message). No ephemeral
        // chip injection needed here anymore.
      }

    } else if (uiEvent === 'open_panel' || uiData.ui_event === 'open_panel') {
      var panel = uiData.panel;
      if (panel === 'documents') {
        import('./documentLibrary.js?v=20261231release104').then(function(mod) {
          var fn = mod.openLibrary || (mod.default && mod.default.openLibrary);
          if (fn) fn();
        }).catch(function(){});
      } else if (panel === 'gallery') {
        import('./gallery.js?v=20261231release104').then(function(mod) {
          var fn = mod.openGallery || (mod.default && mod.default.openGallery);
          if (fn) fn();
        }).catch(function(){});
      } else if (panel === 'calendar') {
        import('./calendar.js?v=20261231release104').then(function(mod) {
          var viewFn = mod.openCalendarView || (mod.default && mod.default.openCalendarView);
          var fn = mod.openCalendar || (mod.default && mod.default.openCalendar);
          if (viewFn && (uiData.view || uiData.target_date)) viewFn(uiData.view || 'month', uiData.target_date || '');
          else if (fn) fn();
        }).catch(function(){});
      } else if (panel === 'email') {
        import('./emailLibrary.js?v=20261205bubbleactions2').then(function(mod) {
          var fn = mod.openEmailLibrary || (mod.default && mod.default.openEmailLibrary);
          if (fn) fn();
        }).catch(function(){});
      } else if (panel === 'sessions') {
        import('./sessions.js').then(function(mod) {
          var fn = mod.openLibrary || (mod.default && mod.default.openLibrary);
          if (fn) fn();
        }).catch(function(){});
      } else if (panel === 'cookbook') {
        import('./cookbook.js').then(function(mod) {
          var fn = mod.open || (mod.default && mod.default.open);
          if (fn) fn(uiData.view ? { tab: uiData.view } : undefined);
        }).catch(function(){});
      } else if (panel === 'notes') {
        import('./notes.js?v=20261216inlinenotes37').then(function(mod) {
          var fn = mod.openPanel || mod.openNotes || (mod.default && (mod.default.openPanel || mod.default.openNotes));
          if (fn) fn();
        }).catch(function(){});
      } else if (panel === 'tasks') {
        document.getElementById('tool-tasks-btn')?.click();
      } else if (panel === 'theme' || panel === 'themes') {
        import('./theme.js?v=20261231release104').then(function(mod) {
          var fn = mod.togglePopup || (mod.default && mod.default.togglePopup);
          var modal = document.getElementById('theme-modal');
          if (modal && modal.classList.contains('hidden') && fn) fn();
          else if (!modal && fn) fn();
          else if (modal) modal.classList.remove('hidden');
        }).catch(function(){
          var btn = document.getElementById('tool-theme-btn') || document.getElementById('rail-theme');
          if (btn) btn.click();
        });
      } else if (panel === 'memories' || panel === 'skills' || panel === 'settings') {
        // These live in the sidebar / settings drawer — most just need
        // an existing button click.
        var ids = { memories: 'tool-memory-btn', skills: 'tool-skills-btn', settings: 'open-settings-btn' };
        var btn = document.getElementById(ids[panel]);
        if (panel === 'settings') {
          import('./settings.js?v=20261231release104').then(function(mod) {
            var fn = mod.open || (mod.default && mod.default.open);
            if (fn) fn();
            else if (btn) btn.click();
          }).catch(function(){ if (btn) btn.click(); });
        } else if (btn) btn.click();
      }

    } else if (uiEvent === 'open_email_reply' || uiData.ui_event === 'open_email_reply') {
      try {
        var activeCtx = documentModule && documentModule.getActiveEmailComposerContext
          ? documentModule.getActiveEmailComposerContext()
          : null;
        var sameActiveDraft = activeCtx
          && String(activeCtx.sourceUid || '') === String(uiData.uid || '')
          && String(activeCtx.sourceFolder || 'INBOX') === String(uiData.folder || 'INBOX');
        var existingDocId = sameActiveDraft && activeCtx.docId
          ? activeCtx.docId
          : (documentModule && documentModule.findEmailDocId
            ? documentModule.findEmailDocId(uiData.uid, uiData.folder || 'INBOX')
            : null);
        if (existingDocId && documentModule.replaceEmailReplyBody) {
          if (documentModule.loadDocument) documentModule.loadDocument(existingDocId);
          documentModule.replaceEmailReplyBody(existingDocId, uiData.body || '', { force: true });
          if (uiModule && uiModule.showToast) uiModule.showToast('Wrote reply into the open email');
          return;
        }
      } catch (e) {
        console.warn('open_email_reply existing draft update failed:', e);
      }
        import('./emailInbox.js?v=20261231release104').then(function(mod) {
        var fn = mod.openReplyDraft || (mod.default && mod.default.openReplyDraft);
        if (fn) fn(uiData.uid, uiData.folder || 'INBOX', uiData.mode || 'reply', uiData.body || '');
      }).catch(function(e) {
        console.warn('open_email_reply failed:', e);
      });
    }
  } catch(e) {
    console.warn('ui_control handler error:', e);
  }
}

/**
 * Notify user when a background stream completes.
 */
export function notifyStreamComplete(sessionId, query) {
  var isHidden = document.hidden;
  var isOtherSession = sessionModule && sessionModule.getCurrentSessionId() !== sessionId;
  if (!isHidden && !isOtherSession) return;
  if (!('Notification' in window) || Notification.permission !== 'granted') return;
  var body = query ? 'Response to "' + query.substring(0, 60) + '" is ready' : 'Your chat response has completed';
  var notification = new Notification('Response Complete', {
    body: body,
    tag: 'stream-' + sessionId,
  });
  notification.onclick = function() {
    window.focus();
    if (isOtherSession && sessionModule) {
      sessionModule.selectSession(sessionId);
    }
    notification.close();
  };
  setTimeout(function() { notification.close(); }, 10000);
}

/**
 * Insert a clickable in-chat toast when a background stream finishes.
 */
export function insertStreamDoneToast(sessionId, query) {
  if (
    sessionModule
    && sessionModule.getCurrentSessionId
    && sessionModule.getCurrentSessionId() !== sessionId
  ) {
    if (uiModule && uiModule.showToast) uiModule.showToast('Response ready in another chat', 4000);
    return;
  }
  var box = document.getElementById('chat-history');
  if (!box) return;
  var sessions = sessionModule ? sessionModule.getSessions() : [];
  var sess = sessions.find(function(s) { return s.id === sessionId; });
  var name = sess ? sess.name : 'another session';
  var preview = query ? '"' + query.substring(0, 50) + (query.length > 50 ? '...' : '') + '"' : '';
  var div = document.createElement('div');
  div.className = 'msg msg-system stream-done-toast';
  div.innerHTML = '<div class="body">'
    + '<span class="stream-done-indicator">●</span>'
    + '<span>Response ready in <strong>' + (name || 'session').replace(/</g, '&lt;') + '</strong>'
    + (preview ? ' &mdash; ' + preview.replace(/</g, '&lt;') : '')
    + '</span>'
    + '</div>';
  div.addEventListener('click', function() {
    if (sessionModule) sessionModule.selectSession(sessionId);
  });
  box.appendChild(div);
  uiModule.scrollHistory();
}

/**
 * Notify when research completes (browser notification).
 */
export function notifyResearchComplete(sessionId, query) {
  var isHidden = document.hidden;
  var isOtherSession = sessionModule && sessionModule.getCurrentSessionId() !== sessionId;
  if (!isHidden && !isOtherSession) return;
  if (!('Notification' in window) || Notification.permission !== 'granted') return;
  var body = query ? 'Research on "' + query.substring(0, 60) + '" is ready' : 'Your deep research has completed';
  var notification = new Notification('Research Complete', {
    body: body,
    tag: 'research-' + sessionId,
  });
  notification.onclick = function() {
    window.focus();
    if (isOtherSession && sessionModule) {
      sessionModule.selectSession(sessionId);
    }
    notification.close();
  };
  setTimeout(function() { notification.close(); }, 10000);
}

const chatStream = {
  handleUIControl,
  notifyStreamComplete,
  insertStreamDoneToast,
  notifyResearchComplete,
};

export default chatStream;
