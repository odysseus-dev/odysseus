// Text-to-speech settings panel.
// Extracted from static/js/settings.js; settings.js imports initTtsSettings and
// calls it from the same init point so load order and init sequence stay intact.

import { byId as el } from './dom.js';
import { postSettings as _postSettings } from './api.js';
import {
  inferTtsProvider,
  voiceOptionsForProvider,
  defaultVoiceForProvider,
  isTtsCapableEndpoint,
  isTtsModelForProvider,
  ttsModelsForEndpoint,
  ttsProviderForEndpoint,
} from './ttsVoices.js';

export async function initTtsSettings({ restricted = () => false } = {}) {
  var provSel = el('set-ttsProviderSelect');
  var modelSelect = el('set-ttsModelSelect');
  var modelInput = el('set-ttsModelInput');
  var voiceSelect = el('set-ttsVoiceSelect');
  var voiceInput = el('set-ttsVoiceInput');
  var modelRow = el('set-ttsModelRow');
  var voiceRow = el('set-ttsVoiceRow');
  var speedSelect = el('set-ttsSpeedSelect');
  var speedRow = el('set-ttsSpeedRow');
  var endpointUrlRow = el('set-ttsEndpointUrlRow');
  var endpointUrlInput = el('set-ttsEndpointUrlInput');
  var apiKeyRow = el('set-ttsApiKeyRow');
  var apiKeyInput = el('set-ttsApiKeyInput');
  var apiKeyClearBtn = el('set-ttsApiKeyClearBtn');
  var endpointHint = el('set-ttsEndpointHint');
  var ttsEmptyState = el('set-ttsEmptyState');
  var ttsMsg = el('set-ttsSettingsMsg');
  var ttsEnabledToggle = el('set-ttsEnabledToggle');
  var ttsConfigWrap = provSel ? provSel.closest('div[style*="flex-direction"]') : null;
  var sttEnabledToggle = el('set-sttEnabledToggle');
  var sttModelSelect = el('set-sttModelSelect');
  var sttDeviceSelect = el('set-sttDeviceSelect');
  var sttMsg = el('set-sttSettingsMsg');

  var endpointDetails = {};
  var useVoiceSelect = false;
  var savedApiKey = false;
  var initialModel = '';
  var ttsCapableEndpointCount = 0;
  var canManageSettings = false;
  var endpointsAuthoritative = false;
  var keyTargetUrl = null;
  var keyEnteredValue = '';
  var lastKnownEndpointUrl = '';
  var saveChain = Promise.resolve();
  var saveSeq = 0;

  function currentEndpointUrl() {
    return endpointUrlInput ? endpointUrlInput.value.trim() : '';
  }
  function canonicalUrl(raw) {
    var text = String(raw || '').trim();
    if (!text) return '';
    try {
      var parsed = new URL(text);
      var proto = parsed.protocol.toLowerCase();
      var path = (parsed.pathname || '').replace(/\/+$/, '');
      if (proto === 'http:' || proto === 'https:') {
        var auth = (parsed.username || parsed.password)
          ? (parsed.username + ':' + parsed.password + '@')
          : '';
        return proto + '//' + auth + parsed.host.toLowerCase() + path + parsed.search + parsed.hash;
      }
      return parsed.href.replace(/\/+(?=[?#]|$)/, '');
    } catch (_) {
      return text.replace(/\/+$/, '');
    }
  }
  function recordTypedKey() {
    var val = apiKeyInput ? apiKeyInput.value : '';
    if (val.trim()) {
      keyEnteredValue = val;
      keyTargetUrl = canonicalUrl(currentEndpointUrl());
    } else {
      keyEnteredValue = '';
      keyTargetUrl = null;
    }
  }
  function clearStaleKeyForUrlChange(newCanonicalUrl) {
    if (newCanonicalUrl === lastKnownEndpointUrl) return;
    lastKnownEndpointUrl = newCanonicalUrl;
    if (apiKeyInput && keyTargetUrl !== null && keyTargetUrl !== newCanonicalUrl) {
      if (apiKeyInput.value === keyEnteredValue) {
        apiKeyInput.value = '';
      }
      keyEnteredValue = '';
      keyTargetUrl = null;
    }
  }

  function providerKind() {
    var prov = provSel.value || '';
    if (prov === 'custom') return 'custom';
    if (prov.startsWith('endpoint:')) return 'endpoint';
    if (prov === 'browser' || prov === 'local' || prov === 'disabled') return prov;
    return 'disabled';
  }
  function isEndpoint() { return providerKind() === 'endpoint'; }
  function optionExists(select, value) {
    return Array.prototype.some.call(select.options, function(option) {
      return option.value === value;
    });
  }
  function updateTtsEmptyState() {
    if (!ttsEmptyState) return;
    ttsEmptyState.style.display = (endpointsAuthoritative && ttsCapableEndpointCount === 0) ? 'block' : 'none';
  }
  function syncApiKeyUi(opts) {
    opts = opts || {};
    if (apiKeyInput) {
      if (opts.clearInput === true ||
          (Object.prototype.hasOwnProperty.call(opts, 'clearIfUnchanged') &&
           apiKeyInput.value === opts.clearIfUnchanged)) {
        apiKeyInput.value = '';
      }
      apiKeyInput.placeholder = savedApiKey ? 'Saved key (leave blank to keep)' : 'Optional API key';
    }
    if (apiKeyClearBtn) {
      apiKeyClearBtn.style.display = savedApiKey ? '' : 'none';
    }
  }
  function getModel() {
    if (isEndpoint()) return modelSelect.value;
    return modelInput.value;
  }
  function getEndpointId() {
    var prov = provSel.value || '';
    return prov.startsWith('endpoint:') ? prov.slice('endpoint:'.length) : '';
  }
  function getEndpointDetails() {
    return endpointDetails[getEndpointId()] || null;
  }
  function getVoice() {
    return useVoiceSelect ? voiceSelect.value : voiceInput.value;
  }
  function getInferredProvider() {
    return inferTtsProvider({
      provider: provSel.value,
      endpoint: getEndpointDetails(),
      endpointUrl: providerKind() === 'custom' && endpointUrlInput ? endpointUrlInput.value : '',
      model: getModel(),
    });
  }
  function voiceLabel(voice) {
    if (voice.indexOf('_') !== -1) return voice;
    return voice.charAt(0).toUpperCase() + voice.slice(1);
  }
  function populateVoiceSelect(voices, selected) {
    voiceSelect.innerHTML = '';
    voices.forEach(function(voice) {
      var opt = document.createElement('option');
      opt.value = voice;
      opt.textContent = voiceLabel(voice);
      voiceSelect.appendChild(opt);
    });
    voiceSelect.value = voices.indexOf(selected) !== -1 ? selected : voices[0];
  }

  function updateVoicePicker(options) {
    options = options || {};
    var provider = getInferredProvider();
    var voices = voiceOptionsForProvider(provider);
    var current = getVoice();
    if (options.resetForBrowser && provider === 'browser') current = '';
    if (options.resetForLocal && provider === 'local') {
      current = defaultVoiceForProvider('local') || 'af_heart';
    }

    if (voices && voices.length) {
      var selected = voices.indexOf(current) !== -1
        ? current
        : (defaultVoiceForProvider(provider) || voices[0]);
      populateVoiceSelect(voices, selected);
      voiceSelect.style.display = '';
      voiceInput.style.display = 'none';
      voiceInput.value = selected;
      voiceInput.placeholder = provider === 'xai' ? 'eve' : 'alloy';
      voiceInput.title = '';
      useVoiceSelect = true;
    } else {
      voiceSelect.style.display = 'none';
      voiceInput.style.display = provider === 'disabled' ? 'none' : '';
      voiceInput.value = current;
      if (provider === 'local') {
        voiceInput.placeholder = 'af_heart';
      } else {
        voiceInput.placeholder = provider === 'browser' ? 'OS default voice'
          : 'voice id (provider-specific; check docs)';
      }
      voiceInput.title = provider === 'generic'
        ? 'No built-in list for this endpoint; enter the voice ID from the provider documentation.'
        : '';
      useVoiceSelect = false;
    }
  }

  function rebuildModelOptions(endpointId, selected) {
    var endpoint = endpointDetails[endpointId];
    var models = ttsModelsForEndpoint(endpoint);
    var endpointProvider = ttsProviderForEndpoint(endpoint);
    if (selected && models.indexOf(selected) < 0 &&
        (!endpoint || isTtsModelForProvider(endpointProvider, selected))) {
      models.unshift(selected);
    }
    modelSelect.innerHTML = '';
    models.forEach(function(m) {
      var opt = document.createElement('option');
      opt.value = m;
      opt.textContent = m;
      modelSelect.appendChild(opt);
    });
    if (selected) modelSelect.value = selected;
    if (!modelSelect.value && models.length) modelSelect.value = models[0];
  }

  function updateVisibility(selectedModel, voiceOptions) {
    var kind = providerKind();
    var showApi = kind === 'endpoint' || kind === 'custom';
    if (endpointUrlRow) endpointUrlRow.style.display = kind === 'custom' ? 'flex' : 'none';
    if (apiKeyRow) apiKeyRow.style.display = kind === 'custom' ? 'flex' : 'none';
    if (endpointHint) endpointHint.style.display = showApi ? 'block' : 'none';
    modelRow.style.display = showApi ? 'flex' : 'none';
    voiceRow.style.display = kind === 'disabled' ? 'none' : 'flex';
    speedRow.style.display = kind === 'disabled' ? 'none' : 'flex';
    if (kind === 'endpoint') {
      modelSelect.style.display = ''; modelInput.style.display = 'none';
      rebuildModelOptions(getEndpointId(), selectedModel || modelSelect.value);
    } else {
      modelSelect.style.display = 'none'; modelInput.style.display = '';
    }
    updateVoicePicker(voiceOptions);
  }

  try {
    // The endpoint pool is admin-only; a restricted caller's card is locked.
    const isRestricted = typeof restricted === 'function' ? await restricted() : false;
    canManageSettings = !isRestricted;
    if (canManageSettings) {
      const epRes = await fetch('/api/model-endpoints', { credentials: 'same-origin' });
      if (epRes.ok) {
        var endpoints = await epRes.json();
        if (!Array.isArray(endpoints)) throw new Error('Unexpected endpoint list');
        endpoints.forEach(function(ep) {
          endpointDetails[ep.id] = ep;
          if (!ep.is_enabled) return;
          if (!isTtsCapableEndpoint(ep)) return;
          ttsCapableEndpointCount += 1;
          var opt = document.createElement('option');
          opt.value = 'endpoint:' + ep.id;
          opt.textContent = ep.name + ' (API)';
          provSel.appendChild(opt);
        });
        endpointsAuthoritative = true;
      } else if (epRes.status !== 401 && epRes.status !== 403) {
        console.warn('[settings] unexpected response from /api/model-endpoints: HTTP ' + epRes.status);
      }
    }
    updateTtsEmptyState();
  } catch (e) {
    console.warn('Failed to load endpoints for TTS', e);
    endpointsAuthoritative = false;
    updateTtsEmptyState();
  }

  var migration = {};
  try {
    var settingsRes = await fetch('/api/auth/settings', { credentials: 'same-origin' });
    var settings = await settingsRes.json();
    var savedProvider = settings.tts_provider;
    if (savedProvider === 'api' || savedProvider === 'custom_endpoint') {
      savedProvider = 'custom';
      settings.tts_provider = 'custom';
      if (canManageSettings) migration.tts_provider = 'custom';
    }
    if (savedProvider && !optionExists(provSel, savedProvider)) {
      // Never auto-save tts_provider: "disabled" on load. Whether the endpoint
      // pool failed to load, the caller is restricted, or the saved endpoint is
      // disabled/has no listed models, keep the stored selection visible and
      // untouched until an admin explicitly changes it.
      var preserved = document.createElement('option');
      preserved.value = savedProvider;
      var savedEp = savedProvider.indexOf('endpoint:') === 0
        ? endpointDetails[savedProvider.slice('endpoint:'.length)]
        : null;
      var preservedLabel = savedEp && savedEp.name ? savedEp.name : savedProvider;
      preserved.textContent = canManageSettings ? (preservedLabel + ' (unavailable)') : preservedLabel;
      provSel.appendChild(preserved);
    }
    if (savedProvider) provSel.value = savedProvider;
    if (settings.tts_model) { initialModel = settings.tts_model; modelSelect.value = settings.tts_model; modelInput.value = settings.tts_model; }
    if (settings.tts_voice) { voiceSelect.value = settings.tts_voice; voiceInput.value = settings.tts_voice; }
    if (settings.tts_speed) { speedSelect.value = settings.tts_speed; }
    if (endpointUrlInput && settings.tts_endpoint_url) endpointUrlInput.value = settings.tts_endpoint_url;
    lastKnownEndpointUrl = canonicalUrl(currentEndpointUrl());
    keyTargetUrl = null;
    keyEnteredValue = '';
    savedApiKey = !!settings.tts_api_key;
    syncApiKeyUi({ clearInput: true });
    if (ttsEnabledToggle) ttsEnabledToggle.checked = settings.tts_enabled !== false;
    if (sttEnabledToggle) sttEnabledToggle.checked = settings.stt_enabled !== false;
    if (sttModelSelect && settings.stt_model) sttModelSelect.value = settings.stt_model;
    if (sttDeviceSelect && settings.stt_device) sttDeviceSelect.value = settings.stt_device;

    if (canManageSettings && endpointsAuthoritative && isEndpoint() && initialModel) {
      var endpoint = getEndpointDetails();
      if (endpoint && endpoint.is_enabled !== false) {
        var allowedModels = ttsModelsForEndpoint(endpoint);
        var endpointProvider = ttsProviderForEndpoint(endpoint);
        if (allowedModels.length && allowedModels.indexOf(initialModel) === -1 &&
            !isTtsModelForProvider(endpointProvider, initialModel)) {
          var nearestModel = allowedModels[0] || '';
          if (nearestModel) {
            initialModel = nearestModel;
            settings.tts_model = nearestModel;
            migration.tts_model = nearestModel;
            modelSelect.value = nearestModel;
            modelInput.value = nearestModel;
          }
        }
      }
    }
  } catch (e) { console.warn('Failed to load TTS settings', e); }

  if (canManageSettings && Object.keys(migration).length) {
    try { await _postSettings(migration); }
    catch (e) { console.warn('Failed to migrate TTS settings', e); }
  }

  function syncTtsDisabled() {
    var off = ttsEnabledToggle && !ttsEnabledToggle.checked;
    var card = ttsEnabledToggle ? ttsEnabledToggle.closest('.admin-card') : null;
    if (card) card.style.opacity = off ? '0.45' : '';
    if (ttsConfigWrap) ttsConfigWrap.style.pointerEvents = off ? 'none' : '';
  }
  syncTtsDisabled();
  updateVisibility(initialModel || modelSelect.value || modelInput.value);

  function saveTTS(options) {
    options = options || {};
    if (!canManageSettings) return Promise.resolve();

    var kind = providerKind();
    var payload = {
      tts_enabled: ttsEnabledToggle ? ttsEnabledToggle.checked : true,
      tts_provider: provSel.value,
      tts_model: getModel() || 'tts-1',
      tts_voice: getVoice() || defaultVoiceForProvider(getInferredProvider()) || 'alloy',
      tts_speed: speedSelect.value || '1'
    };
    var submittedKey = '';
    var submittedKeyTarget = '';
    var sentKey = false;
    if (kind === 'custom') {
      var endpointUrl = currentEndpointUrl();
      var activeCanonicalUrl = canonicalUrl(endpointUrl);
      payload.tts_endpoint_url = endpointUrl;
      if (options.clearApiKey) {
        payload.tts_api_key = '';
        submittedKey = apiKeyInput ? apiKeyInput.value : '';
        sentKey = true;
      } else {
        var candidateKey = apiKeyInput ? apiKeyInput.value : '';
        var trimmedKey = candidateKey.trim();
        if (trimmedKey && activeCanonicalUrl && keyTargetUrl === activeCanonicalUrl) {
          payload.tts_api_key = trimmedKey;
          submittedKey = candidateKey;
          submittedKeyTarget = keyTargetUrl;
          sentKey = true;
        }
      }
    }

    var seq = ++saveSeq;
    var run = saveChain.then(async function() {
      try {
        var res = await _postSettings(payload);
        var updated = null;
        try {
          if (res && typeof res.json === 'function') updated = await res.json();
        } catch (_) {}
        if (kind === 'custom') {
          var shouldClearInput = false;
          if (options.clearApiKey) {
            shouldClearInput = true;
          } else if (sentKey && keyEnteredValue === submittedKey && keyTargetUrl === submittedKeyTarget) {
            keyEnteredValue = '';
            keyTargetUrl = null;
            shouldClearInput = true;
          }
          if (seq === saveSeq) {
            if (updated && typeof updated === 'object' && Object.prototype.hasOwnProperty.call(updated, 'tts_api_key')) {
              savedApiKey = !!updated.tts_api_key;
            } else if (options.clearApiKey) {
              savedApiKey = false;
            } else if (sentKey && submittedKey.trim()) {
              savedApiKey = true;
            }
          }
          // Only clear the input if it still holds the exact value just sent for
          // the same destination URL, so typing a key for a new URL while another
          // save is in flight is never truncated.
          syncApiKeyUi(shouldClearInput ? { clearIfUnchanged: submittedKey } : {});
        }
        if (seq === saveSeq) {
          ttsMsg.textContent = 'Saved'; ttsMsg.style.color = 'var(--fg)'; setTimeout(() => { ttsMsg.textContent = ''; }, 2000);
          var overflowTts = el('overflow-tts-btn');
          if (overflowTts) {
            var ttsOff = payload.tts_enabled === false || !payload.tts_provider || payload.tts_provider === 'disabled';
            overflowTts.style.display = ttsOff ? 'none' : '';
          }
          if (window.aiTTSManager) window.aiTTSManager.checkAvailability();
        }
      } catch (e) {
        if (seq === saveSeq) {
          ttsMsg.textContent = e.status === 403 ? 'Admin access is required to change these settings.' : 'Failed to save';
          ttsMsg.style.color = 'var(--red)';
        }
      }
    });
    saveChain = run.catch(function() {});
    return run;
  }

  async function saveAndClearCache(options) {
    await saveTTS(options);
    if (!canManageSettings) return;
    fetch('/api/tts/clear-cache', { method: 'POST', credentials: 'same-origin' }).catch(function(){});
  }

  provSel.addEventListener('change', function() {
    var kind = providerKind();
    if (kind === 'custom' && !modelInput.value) modelInput.value = 'tts-1';
    updateVisibility(
      kind === 'endpoint' ? modelSelect.value : modelInput.value,
      { resetForBrowser: kind === 'browser', resetForLocal: kind === 'local' }
    );
    saveTTS();
  });
  modelSelect.addEventListener('change', function() {
    updateVoicePicker();
    saveAndClearCache();
  });
  modelInput.addEventListener('change', function() {
    updateVoicePicker();
    saveTTS();
  });
  voiceSelect.addEventListener('change', function() { saveAndClearCache(); });
  voiceInput.addEventListener('change', function() { saveTTS(); });
  speedSelect.addEventListener('change', function() { saveAndClearCache(); });
  if (endpointUrlInput) {
    endpointUrlInput.addEventListener('input', function() {
      clearStaleKeyForUrlChange(canonicalUrl(currentEndpointUrl()));
    });
    endpointUrlInput.addEventListener('change', function() {
      clearStaleKeyForUrlChange(canonicalUrl(currentEndpointUrl()));
      updateVoicePicker();
      saveAndClearCache();
    });
  }
  if (apiKeyInput) {
    apiKeyInput.addEventListener('input', recordTypedKey);
    apiKeyInput.addEventListener('change', function() {
      recordTypedKey();
      saveTTS();
    });
  }
  if (apiKeyClearBtn) {
    apiKeyClearBtn.addEventListener('click', function() {
      keyEnteredValue = '';
      keyTargetUrl = null;
      saveAndClearCache({ clearApiKey: true });
    });
  }
  if (ttsEnabledToggle) ttsEnabledToggle.addEventListener('change', function() { syncTtsDisabled(); saveTTS(); });

  async function saveSTT() {
    if (!canManageSettings) return;
    var payload = {
      stt_enabled: sttEnabledToggle ? sttEnabledToggle.checked : true,
    };
    if (sttModelSelect && sttModelSelect.value) payload.stt_model = sttModelSelect.value;
    if (sttDeviceSelect && sttDeviceSelect.value) payload.stt_device = sttDeviceSelect.value;
    try {
      await _postSettings(payload);
      if (sttMsg) {
        sttMsg.textContent = 'Saved';
        sttMsg.style.color = 'var(--fg)';
        setTimeout(function() { sttMsg.textContent = ''; }, 2000);
      }
      if (window.voiceRecorder && typeof window.voiceRecorder.checkAvailability === 'function') {
        window.voiceRecorder.checkAvailability();
      }
    } catch (e) {
      if (sttMsg) {
        sttMsg.textContent = e.status === 403 ? 'Admin access is required to change these settings.' : 'Failed to save';
        sttMsg.style.color = 'var(--red)';
      }
    }
  }
  if (sttEnabledToggle) sttEnabledToggle.addEventListener('change', saveSTT);
  if (sttModelSelect) sttModelSelect.addEventListener('change', saveSTT);
  if (sttDeviceSelect) sttDeviceSelect.addEventListener('change', saveSTT);

  // Preview / test button
  var previewBtn = el('set-ttsPreviewBtn');
  if (previewBtn) {
    var previewAudio = null;
    var previewPlaying = false;
    function resetPreview() { previewPlaying = false; previewBtn.textContent = 'Preview'; previewBtn.style.borderColor = ''; }

    previewBtn.addEventListener('click', async function() {
      if (previewPlaying) {
        if (previewAudio) { previewAudio.pause(); previewAudio = null; }
        window.speechSynthesis.cancel();
        resetPreview(); return;
      }
      var prov = provSel.value;
      if (prov === 'disabled') {
        ttsMsg.textContent = 'Select a provider first'; ttsMsg.style.color = 'var(--red, #e55)';
        setTimeout(function() { ttsMsg.textContent = ''; }, 2000); return;
      }
      var testText = 'Hello, this is a test of text to speech.';
      previewPlaying = true; previewBtn.textContent = 'Loading...';
      try {
        if (providerKind() === 'browser') {
          if (!('speechSynthesis' in window)) throw new Error('Browser TTS not supported');
          var utt = new SpeechSynthesisUtterance(testText);
          var voiceVal = getVoice();
          if (voiceVal) {
            var voices = window.speechSynthesis.getVoices();
            var target = voiceVal.toLowerCase();
            var match = voices.find(function(v) { return v.name.toLowerCase() === target; }) ||
                        voices.find(function(v) { return v.name.toLowerCase().includes(target); });
            if (match) utt.voice = match;
          }
          utt.rate = parseFloat(speedSelect.value) || 1;
          previewBtn.textContent = 'Stop'; previewBtn.style.borderColor = 'var(--red, #e55)';
          await new Promise(function(resolve, reject) {
            utt.onend = resolve;
            utt.onerror = function(e) { reject(new Error('Browser TTS: ' + e.error)); };
            window.speechSynthesis.speak(utt);
          });
        } else {
          var res = await fetch('/api/tts/synthesize', {
            method: 'POST', credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ text: testText, format: 'audio' })
          });
          if (!res.ok) { var err = await res.json().catch(function() { return {}; }); throw new Error(err.detail?.message || 'Synthesis failed'); }
          var blob = await res.blob();
          var url = URL.createObjectURL(blob);
          previewAudio = new Audio(url);
          previewBtn.textContent = 'Stop'; previewBtn.style.borderColor = 'var(--red, #e55)';
          await new Promise(function(resolve, reject) {
            previewAudio.onended = function() { URL.revokeObjectURL(url); previewAudio = null; resolve(); };
            previewAudio.onerror = function() { URL.revokeObjectURL(url); previewAudio = null; reject(new Error('Playback failed')); };
            previewAudio.play().catch(reject);
          });
        }
      } catch (e) {
        ttsMsg.textContent = 'Preview failed: ' + e.message; ttsMsg.style.color = 'var(--red, #e55)';
        setTimeout(function() { ttsMsg.textContent = ''; }, 3000);
      } finally {
        resetPreview();
      }
    });
  }
}
