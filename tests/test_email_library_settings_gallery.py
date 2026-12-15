from pathlib import Path


SETTINGS_PAGE = Path('static/js/emailLibrary/settingsPage.js')


def test_email_library_settings_gallery_has_no_undefined_back_reference():
    source = SETTINGS_PAGE.read_text()
    assert 'inlineBack' not in source
    assert '_applyEmailLibrarySettingsGallery' in source
    assert 'home.hidden = true' in source
    assert 'target.hidden = key !== selected' in source


def test_email_library_settings_gallery_assets_are_cache_busted():
    source = Path('static/js/emailLibrary/index.js').read_text()
    assert 'settingsPage.js?v=20261129emailbackright1' in source
