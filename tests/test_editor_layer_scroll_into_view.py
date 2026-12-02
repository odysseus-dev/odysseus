from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PANEL = ROOT / "static" / "js" / "editor" / "layer-panel.js"


def test_active_layer_row_scrolls_into_view():
    src = PANEL.read_text(encoding="utf-8")
    assert "const prevScrollTop = list.scrollTop;" in src
    assert "const activeRow = state.activeLayerId" in src
    assert 'list.querySelector(`.ge-layer-item[data-layer-id="${state.activeLayerId}"]`)' in src
    # Already-visible rows keep the user's scroll position; off-screen rows are
    # scrolled into view (centred when possible).
    assert "const visible = rowBottom > prevScrollTop + 4 && rowTop < prevScrollTop + list.clientHeight - 4;" in src
    assert "list.scrollTop = visible" in src
    assert ": Math.max(0, rowTop - Math.max(0, (list.clientHeight - activeRow.offsetHeight) / 2));" in src
    assert "list.scrollTop = prevScrollTop;" in src
