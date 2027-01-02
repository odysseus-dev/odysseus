"""Phones export vCard 2.1 with names and addresses in quoted-printable.

The parser kept the encoded text, so a contact was saved as "=D0=9E=D0=BA..."
and could not be found by name. A long value continues on the next line after a
trailing "=", and everything after that line break was lost.
"""
import pytest

import routes.contacts.contacts_routes as contacts_mod
from routes.contacts.contacts_routes import _parse_vcards

NAME = "Оксана Приклад"


def _encode(text, charset="utf-8"):
    return "".join(f"={byte:02X}" for byte in text.encode(charset))


def _card(*lines, newline="\r\n"):
    return newline.join(["BEGIN:VCARD", "VERSION:2.1", *lines, "END:VCARD", ""])


def _parse_one(*lines, newline="\r\n"):
    contacts = _parse_vcards(_card(*lines, newline=newline))
    assert len(contacts) == 1
    return contacts[0]


@pytest.mark.parametrize("params, charset", [
    ("CHARSET=UTF-8;ENCODING=QUOTED-PRINTABLE", "utf-8"),
    ("ENCODING=QUOTED-PRINTABLE;CHARSET=UTF-8", "utf-8"),
    ("encoding=quoted-printable", "utf-8"),
    ("QUOTED-PRINTABLE;CHARSET=windows-1251", "windows-1251"),
    ("ENCODING=QUOTED-PRINTABLE;CHARSET=no-such-charset", "utf-8"),
    ("ENCODING=QUOTED-PRINTABLE;CHARSET=base64", "utf-8"),
])
def test_encoded_name(params, charset):
    contact = _parse_one(f"FN;{params}:{_encode(NAME, charset)}", "TEL;CELL:+15550100")
    assert contact["name"] == NAME
    assert contact["phones"] == ["+15550100"]


@pytest.mark.parametrize("newline", ["\r\n", "\n"])
def test_long_name_continues_after_a_trailing_equals_sign(newline):
    encoded = _encode(NAME)
    value = f"={newline}".join([encoded[:30], encoded[30:60], encoded[60:]])
    contact = _parse_one(
        f"FN;CHARSET=UTF-8;ENCODING=QUOTED-PRINTABLE:{value}",
        "TEL;CELL:+15550100",
        newline=newline,
    )
    assert contact["name"] == NAME
    assert contact["phones"] == ["+15550100"]


def test_encoded_address_keeps_its_parts():
    street = _encode("вул. Прикладна; 1\r\nпід'їзд 2")
    contact = _parse_one(
        "FN:Ada Example",
        f"ADR;HOME;CHARSET=UTF-8;ENCODING=QUOTED-PRINTABLE:;;{street};{_encode('Київ')};;01001;",
    )
    assert contact["address"] == "вул. Прикладна; 1\nпід'їзд 2, Київ, 01001"


def test_plain_values_with_equals_signs_are_left_alone():
    contact = _parse_one("FN:Ada =41 Example=", "EMAIL;INTERNET:ada=3Dx@example.com")
    assert contact["name"] == "Ada =41 Example="
    assert contact["emails"] == ["ada=3Dx@example.com"]


def test_import_stores_the_readable_name(monkeypatch, tmp_path):
    monkeypatch.setattr(contacts_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(contacts_mod, "LOCAL_CONTACTS_FILE", tmp_path / "contacts.json")
    monkeypatch.setattr(contacts_mod, "_get_carddav_config", lambda: {"url": "", "username": "", "password": ""})
    monkeypatch.setattr(
        contacts_mod, "_contact_cache", {"contacts": [], "by_owner": {}, "fetched_at": None}
    )

    result = contacts_mod._import_vcards(_card(
        f"FN;CHARSET=UTF-8;ENCODING=QUOTED-PRINTABLE:{_encode(NAME)}",
        "EMAIL;INTERNET:oksana@example.com",
    ))

    assert result["imported"] == 1
    assert [c["name"] for c in contacts_mod._load_local_contacts()] == [NAME]
