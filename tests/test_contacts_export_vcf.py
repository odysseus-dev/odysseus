from pathlib import Path

from routes.contacts.contacts_routes import _build_vcard, _contacts_to_vcf

ROOT = Path(__file__).resolve().parents[1]


def test_build_vcard_uses_ios_friendly_v3_fields():
    card = _build_vcard(
        "Ada Lovelace",
        "",
        uid="uid-1",
        emails=["ada@example.com", "ada2@example.com"],
        phones=["+46 70 123 45 67"],
        address="12 Storgatan, Stockholm",
    )
    assert "BEGIN:VCARD\r\n" in card
    assert "VERSION:3.0" in card
    assert "FN:Ada Lovelace" in card
    assert "N:Lovelace;Ada;;;" in card
    assert "EMAIL;TYPE=INTERNET:ada@example.com" in card
    assert "EMAIL;TYPE=INTERNET:ada2@example.com" in card
    assert "TEL;TYPE=CELL:+46 70 123 45 67" in card
    assert "ADR:;;12 Storgatan\\, Stockholm;;;;" in card
    assert card.rstrip().endswith("END:VCARD")


def test_contacts_to_vcf_separates_cards_for_apple_contacts():
    text = _contacts_to_vcf([
        {"uid": "a", "name": "Alice", "emails": ["alice@example.com"]},
        {"uid": "b", "name": "Bob", "emails": ["bob@example.com"], "address": "Main 1"},
    ])
    assert text.count("BEGIN:VCARD") == 2
    assert text.count("END:VCARD") == 2
    # Apple Contacts rejects a blank line between cards.
    assert "END:VCARD\r\nBEGIN:VCARD" in text
    assert "END:VCARD\r\n\r\nBEGIN:VCARD" not in text
    assert "ADR:;;Main 1;;;;" in text
    assert text.endswith("END:VCARD\r\n")


def test_contacts_export_has_ios_inline_path_and_mobile_safe_actions():
    js = (ROOT / "static/js/settings.js").read_text(encoding="utf-8")
    css = (ROOT / "static/css/11-tasks.css").read_text(encoding="utf-8")
    assert "/api/contacts/export.vcf" in js
    assert "navigator.share" in js
    assert "Add All Contacts" in js
    assert "/iPhone|iPad|iPod/i" in js
    assert "Export .vcf" in js
    assert "contacts-manager-actions" in js
    assert ".contacts-manager .contacts-manager-actions" in css
    assert ".contacts-manager .contacts-manager-actions .admin-btn-sm" in css
