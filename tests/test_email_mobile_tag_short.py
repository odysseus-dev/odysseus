from pathlib import Path


def test_mobile_multi_tag_cards_use_short_labels():
    css = Path("static/css/14-email.css").read_text(encoding="utf-8")
    start = css.rindex("@media (max-width: 768px)")
    mobile = css[start:]
    assert "#email-lib-modal .email-card-tags.email-tags-multi .email-tag-full" in mobile
    assert "#email-lib-modal .email-card-tags.email-tags-multi .email-tag-short" in mobile
    assert "#email-lib-modal .email-card-tags.email-tags-multi .email-tags-more" in mobile
    assert "display: inline;" in mobile
