from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = (ROOT / "static/js/liveBrowser.js").read_text()


def test_reopening_the_panel_reconnects_the_stream():
    assert "if (!wasRunning || !stream) {" in SCRIPT
    start = SCRIPT.index("if (!wasRunning || !stream) {")
    block = SCRIPT[start:start + 700]
    assert "connectStream();" in block
    assert "loadTabs();" in block
    assert "scheduleTabs();" in block


def test_restoring_a_minimized_panel_reloads_tabs():
    start = SCRIPT.index("restoreFn:")
    block = SCRIPT[start:start + 300]
    assert "loadTabs();" in block
    assert "scheduleTabs();" in block


def test_panel_module_version_is_bumped_everywhere():
    version = "liveBrowser.js?v=20270101browserretry"
    index = (ROOT / "static/index.html").read_text()
    chat = (ROOT / "static/js/chat.js").read_text()
    assert version in index
    assert version in chat
    assert "liveBrowser.js?v=20261121freezefix1" not in index
    assert "liveBrowser.js?v=20261121freezefix1" not in chat


def test_private_browser_restart_control_lives_in_settings():
    index = (ROOT / "static/index.html").read_text()
    settings = (ROOT / "static/js/settings.js").read_text()
    assert 'class="lb-icon lb-restart"' not in SCRIPT
    assert 'id="settings-browser-restart"' in index
    assert "settings-browser-restart" in settings
    assert "/api/live-browser/stop" in settings
    assert "/api/live-browser/start" in settings


def test_private_browser_url_go_button_is_removed():
    assert 'class="lb-btn primary lb-go' not in SCRIPT
    assert 'class="lb-go-' not in SCRIPT


def test_private_browser_empty_state_has_no_password_manager_copy():
    assert "password manager" not in SCRIPT
    assert "lb-empty" not in SCRIPT


def test_private_browser_toolbar_has_settings_shortcut():
    assert 'class="lb-icon lb-settings"' in SCRIPT
    assert "open || mod.default?.open" in SCRIPT
    assert "settings.js?v=20261231release104" in SCRIPT


def test_tab_close_hover_is_compact():
    rule = SCRIPT[SCRIPT.index('.lb-tab-close{'):]
    rule = rule[:rule.index('}')]
    assert 'width:18px' in rule
    assert 'height:18px' in rule
    assert 'max-height:18px' in rule
    assert 'padding:0' in rule


def test_minimized_browser_chip_has_an_icon():
    start = SCRIPT.index("Modals.register(MODAL_ID, {")
    block = SCRIPT[start:start + 500]
    assert "label: 'Browser'" in block
    assert "icon: '<svg" in block
    assert 'circle cx="12" cy="12" r="9"' in block


def test_toolbar_launch_autostarts_the_default_home_page():
    assert "btn?.addEventListener('click', () => show(true));" in SCRIPT
    assert "function show(autoStart = false)" in SCRIPT
    assert "const ready = refresh();" in SCRIPT
    assert "if (autoStart) {" in SCRIPT
    assert "if (target) start(target);" in SCRIPT


def test_loading_overlay_uses_ascii_fireflies():
    assert "LB_ASCII_RAMP = ' .,:;irsXA253hMHGS#9B&@'" in SCRIPT
    assert 'class="lb-loading-field"' in SCRIPT
    assert 'class="lb-loading-status"' in SCRIPT
    assert "_lbAsciiStart();" in SCRIPT
    assert "_lbAsciiStop();" in SCRIPT
    assert "} else if (!busy) {" in SCRIPT
    assert "prefers-reduced-motion" in SCRIPT
    assert ".lb-loading-field{" in SCRIPT
    assert "Math.sin(col * 0.42 + row * 0.6 - t * 2.6)" in SCRIPT


def test_loading_status_text_animates_ascii_bars():
    assert "const LB_STATUS_WAVE = ['▁▂▃'" in SCRIPT
    assert "bars.className = 'lb-loading-status-bars'" in SCRIPT
    assert "lbStatusTimer = setInterval(() => {" in SCRIPT
    assert "}, 120);" in SCRIPT
    assert "_lbStatusStop();" in SCRIPT


def test_private_browser_uses_each_sites_own_favicon():
    assert "function _faviconUrl(url)" in SCRIPT
    assert "parsed.protocol !== 'http:' && parsed.protocol !== 'https:'" in SCRIPT
    assert "'/api/live-browser/favicon?url=' + encodeURIComponent(parsed.origin)" in SCRIPT
    assert 'class="lb-priv-icon"' in SCRIPT
    assert 'class="lb-priv-fallback"' in SCRIPT
    assert 'class="lb-tab-favicon"' in SCRIPT
    assert 'class="lb-tab-fallback"' in SCRIPT
    assert 'referrerpolicy="no-referrer"' in SCRIPT
    assert "_applyFavicon(icon.querySelector('.lb-tab-favicon')" in SCRIPT
    assert "activeTab?.url || ''" in SCRIPT
    assert 'M5.2 13l1.4 3.7' not in SCRIPT


def test_private_browser_preview_frame_opens_interactive_browser():
    chat = (ROOT / "static/js/chat.js").read_text()
    frame_at = chat.index("const frame = e.target", chat.index("document.addEventListener('click'"))
    header_at = chat.index("const target = e.target", frame_at)
    frame_branch = chat[frame_at:header_at]
    assert "closest('.private-browser-preview-frame')" in frame_branch
    assert "openPrivateBrowser(url)" in frame_branch
    assert "window.open" not in frame_branch
    header_end = chat.index("}, true);", header_at)
    assert "window.open(url, '_blank', 'noopener,noreferrer')" in chat[header_at:header_end]
    bubble_at = chat.index("document.body.addEventListener('click'")
    assert "browserFrame" not in chat[bubble_at:bubble_at + 1200]


def test_private_browser_preview_shows_open_url_without_icon():
    chat = (ROOT / "static/js/chat.js").read_text()
    renderer = (ROOT / "static/js/chatRenderer.js").read_text()
    for source in (chat, renderer):
        assert 'private-browser-preview-open-icon' not in source
        assert '<rect x="2" y="4" width="20" height="16" rx="2"/>' not in source
        assert 'private-browser-preview-open"' not in source
        assert 'open: ' in source


def test_mobile_taps_open_the_soft_keyboard_for_remote_text_fields():
    assert 'class="lb-icon lb-keyboard"' in SCRIPT
    assert 'class="lb-soft-input"' in SCRIPT
    assert "/api/live-browser/focus" in SCRIPT
    assert "void syncSoftKeyboardToRemote();" in SCRIPT
    assert "document.activeElement !== softInput" in SCRIPT


def test_a_hidden_panel_stops_retrying():
    retry = SCRIPT[SCRIPT.index("es.onerror = () => {"):SCRIPT.index("function disconnectStream()")]
    assert "!overlay?.classList.contains('hidden')) connectStream();" in retry
