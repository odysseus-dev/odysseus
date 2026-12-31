from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SETTINGS = (ROOT / "static/js/emailLibrary/settingsPage.js").read_text()
CSS = (ROOT / "static/css/14-email.css").read_text()


def test_gallery_back_sits_on_email_preferences_header_row():
    assert 'email-library-settings-home-head' in SETTINGS
    assert '<h2>Email Preferences</h2>' in SETTINGS
    assert 'email-settings-gallery-back' in SETTINGS
    assert "home.querySelector('.email-settings-gallery-back')" in SETTINGS
    assert ".email-library-settings-home-head" in CSS
    assert "justify-content: space-between;" in CSS


def test_gallery_back_reuses_settings_back_and_swaps_with_drilldown():
    assert "document.getElementById('email-settings-header-back')?.click()" in SETTINGS
    assert "headerBack.style.display = selected ? 'inline-flex' : 'none'" in SETTINGS
    assert "page.dataset.emailLibraryGallerySelected ? 'inline-flex' : 'none'" in SETTINGS


def test_cleanup_and_auto_reply_icons_are_nudged_left_and_aligned():
    assert ".email-cleanup-logo svg {" in CSS
    assert "top: 0;" in CSS
    assert "  left: 0;" in CSS
    assert ".email-settings-auto-reply-section .email-settings-section-title > svg {" in CSS
    assert "top: -2px;" in CSS
    assert "left: -1px;" in CSS
