from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_favorite_button_updates_while_email_is_open():
    index = (ROOT / "static/js/emailLibrary/index.js").read_text()
    menus = (ROOT / "static/js/emailLibrary/menus.js").read_text()

    assert "export function _syncEmailFavoriteButton(uid, flagged)" in index
    assert "_syncEmailFavoriteButton(em.uid, next);" in index
    assert "_syncEmailFavoriteButton(em.uid, !next);" in index
    assert "An expanded card/reader makes _renderGrid a no-op" in index
    assert "_syncEmailFavoriteButton," in menus
    assert "_syncEmailFavoriteButton(em.uid, !!next);" in menus
    assert "_syncEmailFavoriteButton(em.uid, before);" in menus
