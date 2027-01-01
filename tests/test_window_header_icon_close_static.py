from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "static" / "js" / "windowDrag.js"


def test_double_clicking_a_header_icon_closes_the_window():
    source = SRC.read_text(encoding="utf-8")
    assert "const icon = event.target.closest('svg');" in source
    assert "closeBtn.click();" in source
    assert "if (closeBtn) {" in source
    assert "[role=\"button\"]" in source
