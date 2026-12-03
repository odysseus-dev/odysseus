from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HTML = (ROOT / "static/index.html").read_text()
JS = (ROOT / "static/js/workspace.js").read_text()


def _workspace_button():
    start = HTML.index('id="workspace-indicator-btn"')
    end = HTML.index("</button>", start)
    return HTML[start:end]


def test_workspace_pill_has_no_clear_x_icon():
    button = _workspace_button()
    assert 'aria-label="Open workspace picker"' in button
    assert 'tool-indicator-x' not in button
    assert "Click X to clear" not in JS


def test_workspace_picker_keeps_a_clear_action():
    assert 'id="workspace-clear"' in JS
    assert "clearWorkspace();" in JS
    assert "closeWorkspaceBrowser();" in JS


def test_workspace_assets_are_cache_busted():
    assert "workspace.js?v=20261203workspacemenu1" in (ROOT / "static/app.js").read_text()
    assert "CACHE_NAME = 'odysseus-v" in (ROOT / "static/sw.js").read_text()


def test_workspace_is_on_by_default_and_removal_is_sticky():
    assert "WORKSPACE_DISABLED: 'odysseus-workspace-disabled'" in (ROOT / "static/js/storage.js").read_text()
    assert "Storage.set(KEYS.WORKSPACE_DISABLED, '1')" in JS
    assert "if (isWorkspaceDisabled()) return { ok: false, path: null };" in JS
    assert "if (!current && !isWorkspaceDisabled()) loadDefaultWorkspace();" in JS
    assert "const result = await enableDefaultWorkspace();" in JS
    assert "Turn off" in JS and "Use default" in JS

    chat = (ROOT / "static/js/chat.js").read_text()
    assert "fd.append('workspace_off', 'true')" in chat
