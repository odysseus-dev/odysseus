from pathlib import Path


def test_sidebar_brand_uses_wordmark_without_ship_svg():
    html = Path("static/index.html").read_text(encoding="utf-8")
    css = Path("static/css/01-agent-chat.css").read_text(encoding="utf-8")

    assert '<span class="sidebar-brand-title brand-wordmark" role="img" aria-label="Odysseus"></span>' in html
    assert '<span class="sidebar-brand-title">Odysseus</span>' not in html

    selector = ".sidebar-brand-title.brand-wordmark"
    assert selector in css
    block = css[css.index(selector):css.index(selector) + 200]
    assert "width: 4.83em;" in block
    assert "height: 1.28em;" in block
    assert "background: var(--fg);" in block
