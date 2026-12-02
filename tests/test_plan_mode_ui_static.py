from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SLASH = (ROOT / "static/js/slashCommands.js").read_text(encoding="utf-8")
APP = (ROOT / "static/app.js").read_text(encoding="utf-8")
INDEX = (ROOT / "static/index.html").read_text(encoding="utf-8")


def test_plan_mode_is_only_toggled_by_the_slash_command():
    assert "async function _cmdPlan(" in SLASH
    assert "plan: {" in SLASH
    assert "usage: '/plan [on|off]'" in SLASH
    assert "window.__odysseusSetPlanMode(next)" in SLASH

    assert "_odysseusPlanTabToggle" not in APP
    assert "_odysseusPlanSwipeToggle" not in APP
    assert "plan-mode-status-toggle" not in APP
    assert "plan-mode-status-toggle" not in INDEX
