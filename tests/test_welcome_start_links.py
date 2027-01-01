from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_the_start_page_links_cookbook_and_add_models():
    page = (ROOT / "static/index.html").read_text(encoding="utf-8")
    hint = page.split('id="welcome-start"', 1)[1].split("</div>", 1)[0]
    assert "data-open-cookbook" in hint and "data-open-add-models" in hint
    assert 'data-settings-panel="services"' in page
    assert "settingsModule.open('services')" in (ROOT / "static/app.js").read_text(encoding="utf-8")
