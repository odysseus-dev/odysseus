from pathlib import Path

from tests.helpers.asset_versions import asset_ref


ROOT = Path(__file__).resolve().parents[1]


def test_sidebar_search_can_sort_results():
    html = (ROOT / 'static/index.html').read_text(encoding='utf-8')
    js = (ROOT / 'static/js/search-chat.js').read_text(encoding='utf-8')
    css = (ROOT / 'static/css/01-agent-chat.css').read_text(encoding='utf-8')

    assert 'id="search-sort"' in html
    assert 'value="relevance"' in html
    assert 'value="newest"' in html
    assert 'value="oldest"' in html
    assert 'id="search-controls"' in html

    assert 'function sortResults' in js
    assert "sortMode === 'newest' || sortMode === 'oldest'" in js
    assert 'Date.parse(a.timestamp)' in js
    assert 'SEARCH_SORT_KEY' in js
    assert "sortSelect.addEventListener('change'" in js

    assert '.search-controls' in css
    assert asset_ref("01-agent-chat.css") in html
    assert asset_ref("01-agent-chat.css") in (ROOT / 'static/sw.js').read_text(encoding='utf-8')
