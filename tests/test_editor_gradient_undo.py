"""Undoing an "add effect" step must remove the effect from the layer.

Regression: `_restoreState` rebuilt each layer but never restored `layer.effects`
(only groups got theirs back), so a freshly added gradient survived the first
Ctrl+Z and only disappeared on a second undo that restored an older snapshot.
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HISTORY = (ROOT / "static/js/editor/history.js").read_text(encoding="utf-8")


def test_restore_state_restores_layer_effects():
    assert "layer.effects = Array.isArray(s.effects)" in HISTORY
    assert "? s.effects.map(effect => _normalizeEffect(effect))" in HISTORY
    assert "layer._effectPreview = null;" in HISTORY


def test_restore_state_still_restores_group_effects():
    assert "effects: Array.isArray(group.effects) ? group.effects.map(effect => _normalizeEffect(effect)) : []," in HISTORY
