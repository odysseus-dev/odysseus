from pathlib import Path


def test_sidebar_show_all_is_capped():
    source = Path('static/js/sessions.js').read_text()
    assert 'const SIDEBAR_SHOW_ALL_LIMIT = 100;' in source
    assert 'Math.min(allFlat.length, SIDEBAR_SHOW_ALL_LIMIT)' in source
    assert 'Math.min(unfiled.length, SIDEBAR_SHOW_ALL_LIMIT)' in source
    assert 'Math.min(folderSessions.length, SIDEBAR_SHOW_ALL_LIMIT)' in source
    assert '_showAllSessions ? allFlat.length' not in source
    assert '_showAllSessions ? unfiled.length' not in source
    assert 'folderExpanded ? folderSessions.length' not in source
