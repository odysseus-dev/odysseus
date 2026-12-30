from pathlib import Path

import pytest

from routes import link_preview_routes as preview

from tests.helpers.asset_versions import asset_ref


def test_normalize_url_strips_fragment_and_rejects_unsafe_links():
    assert preview._normalize_url(
        "https://www.reddit.com/r/antiai/comments/1xqjlx1/a_fair_assessment/#lightbox"
    ) == "https://www.reddit.com/r/antiai/comments/1xqjlx1/a_fair_assessment/"

    for bad in ("javascript:alert(1)", "file:///etc/passwd", "https://user:pw@example.com/"):
        with pytest.raises(preview.PreviewError):
            preview._normalize_url(bad)


def test_extract_preview_reads_open_graph_metadata(monkeypatch):
    monkeypatch.setattr(preview, "check_outbound_url", lambda url, **kwargs: (True, "ok"))
    html = """
    <html><head>
      <title>Fallback title</title>
      <meta property="og:title" content="A fair assessment">
      <meta property="og:description" content="A post about AI art.">
      <meta property="og:image" content="/preview.png">
      <meta property="og:site_name" content="Reddit">
    </head></html>
    """
    data = preview._extract_preview(
        html,
        "https://www.reddit.com/r/antiai/comments/1xqjlx1/a_fair_assessment/",
    )
    assert data["title"] == "A fair assessment"
    assert data["description"] == "A post about AI art."
    assert data["image"] == "https://www.reddit.com/preview.png"
    assert data["site_name"] == "Reddit"


def test_generic_blocked_title_falls_back_to_the_url_slug(monkeypatch):
    monkeypatch.setattr(preview, "check_outbound_url", lambda url, **kwargs: (True, "ok"))
    data = preview._extract_preview(
        "<html><head><title>Reddit</title></head></html>",
        "https://www.reddit.com/r/antiai/comments/1xqjlx1/a_fair_assessment/",
    )
    assert data["title"] == "A fair assessment"
    assert data["image"] is None


def test_extract_preview_falls_back_to_title_and_drops_unsafe_image(monkeypatch):
    monkeypatch.setattr(preview, "check_outbound_url", lambda url, **kwargs: (False, "private"))
    data = preview._extract_preview(
        '<html><head><title>Example page</title>'
        '<meta property="og:image" content="http://127.0.0.1/secret.png"></head></html>',
        "https://example.com/article",
    )
    assert data["title"] == "Example page"
    assert data["image"] is None


def test_chat_links_open_preview_before_navigation():
    root = Path(__file__).resolve().parents[1]
    js = (root / "static/js/linkPreview.js").read_text(encoding="utf-8")
    app = (root / "static/app.js").read_text(encoding="utf-8")
    index = (root / "static/index.html").read_text(encoding="utf-8")
    sw = (root / "static/sw.js").read_text(encoding="utf-8")

    assert "event.target.closest('.msg .body a[href]')" in js
    assert "fetch('/api/link-preview?url='" in js
    assert "Open link" in js
    assert '<a class="link-preview-media" target="_blank"' in js
    assert 'link-preview-media-open' in js
    assert "event.preventDefault()" in js
    assert "addEventListener('dblclick'" in js
    assert "anchor.target = '_blank'" in js
    assert "window.open" not in js
    assert "linkPreview.js?v=20261204preloadlinks1" in app
    assert asset_ref("app.js") in index
    assert asset_ref("app.js") in sw


def test_link_preview_open_action_is_rendered_above_media():
    root = Path(__file__).resolve().parents[1]
    js = (root / "static/js/linkPreview.js").read_text(encoding="utf-8")
    css = (root / "static/css/03-agent-chat.css").read_text(encoding="utf-8")
    assert js.index("link-preview-open") < js.index("link-preview-media")
    open_rule = css.split(".link-preview-open {", 1)[1].split("}", 1)[0]
    assert "border-bottom:" in open_rule
    assert "border-top:" not in open_rule
