"""CSV files exported by Google Contacts and Outlook import with their names,
email addresses and phone numbers. The column names are the ones those two
products write; the people are made up."""
import csv
import io

import pytest

import routes.contacts.contacts_routes as contacts_mod


@pytest.fixture
def import_csv(monkeypatch, tmp_path):
    monkeypatch.setattr(contacts_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(contacts_mod, "LOCAL_CONTACTS_FILE", tmp_path / "contacts.json")
    monkeypatch.setattr(contacts_mod, "_get_carddav_config", lambda: {"url": "", "username": "", "password": ""})
    monkeypatch.setattr(
        contacts_mod, "_contact_cache", {"contacts": [], "by_owner": {}, "fetched_at": None}
    )

    def run(text):
        result = contacts_mod._import_csv_contacts(text)
        saved = [(c["name"], c["emails"], c["phones"]) for c in contacts_mod._load_local_contacts()]
        return result, saved

    return run


def _csv_file(header, *rows, quoting=csv.QUOTE_MINIMAL):
    out = io.StringIO()
    writer = csv.DictWriter(out, header, restval="", quoting=quoting)
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue()


GOOGLE = [
    "First Name", "Middle Name", "Last Name", "Phonetic First Name", "Phonetic Middle Name",
    "Phonetic Last Name", "Name Prefix", "Name Suffix", "Nickname", "File As",
    "Organization Name", "Organization Title", "Organization Department", "Birthday", "Notes",
    "Photo", "Labels", "E-mail 1 - Label", "E-mail 1 - Value", "E-mail 2 - Label",
    "E-mail 2 - Value", "Phone 1 - Label", "Phone 1 - Value", "Phone 2 - Label", "Phone 2 - Value",
]
OUTLOOK = [
    "Title", "First Name", "Middle Name", "Last Name", "Suffix", "Company", "Assistant's Phone",
    "Business Fax", "Business Phone", "Business Phone 2", "Company Main Phone", "Home Phone",
    "Mobile Phone", "E-mail Address", "E-mail Type", "E-mail Display Name", "E-mail 2 Address",
    "E-mail 2 Type", "E-mail 2 Display Name", "Notes",
]


def test_google_contacts_export(import_csv):
    result, saved = import_csv(_csv_file(
        GOOGLE,
        {
            "First Name": "Ada", "Middle Name": "B", "Last Name": "Example",
            "Organization Name": "Example Co", "Labels": "* myContacts",
            "E-mail 1 - Label": "* Work", "E-mail 1 - Value": "ada@example.com",
            "E-mail 2 - Label": "Home", "E-mail 2 - Value": "ada.home@example.com",
            "Phone 1 - Label": "Mobile", "Phone 1 - Value": "+1 555 0100",
            "Phone 2 - Label": "Work", "Phone 2 - Value": "+1 555 0101",
        },
        {"First Name": "Ben", "Labels": "* myContacts", "E-mail 1 - Value": "ben@example.com"},
    ))
    assert result == {"imported": 2, "failed": 0, "total": 2}
    assert saved == [
        ("Ada B Example", ["ada@example.com", "ada.home@example.com"], ["+1 555 0100", "+1 555 0101"]),
        ("Ben", ["ben@example.com"], []),
    ]


def test_google_joins_values_with_the_same_label_in_one_cell(import_csv):
    _, saved = import_csv(_csv_file(GOOGLE, {
        "First Name": "Ada",
        "E-mail 1 - Value": "ada@example.com ::: ada.home@example.com",
        "Phone 1 - Value": "+1 555 0100 ::: +1 555 0101",
    }))
    assert saved == [
        ("Ada", ["ada@example.com", "ada.home@example.com"], ["+1 555 0100", "+1 555 0101"]),
    ]


@pytest.mark.parametrize("quoting", [csv.QUOTE_MINIMAL, csv.QUOTE_ALL])
def test_outlook_export(import_csv, quoting):
    result, saved = import_csv(_csv_file(
        OUTLOOK,
        {
            "First Name": "Cara", "Last Name": "Example", "Company": "Example Co",
            "Assistant's Phone": "+1 555 0190", "Business Fax": "+1 555 0191",
            "Business Phone": "+1 555 0102", "Mobile Phone": "+1 555 0103",
            "E-mail Address": "cara@example.com", "E-mail Type": "SMTP",
            "E-mail Display Name": "Cara Example", "E-mail 2 Address": "cara.home@example.com",
        },
        {"First Name": "Dan", "Last Name": "Sample", "E-mail Address": "dan@example.com"},
        quoting=quoting,
    ))
    assert result == {"imported": 2, "failed": 0, "total": 2}
    assert saved == [
        ("Cara Example", ["cara@example.com", "cara.home@example.com"], ["+1 555 0102", "+1 555 0103"]),
        ("Dan Sample", ["dan@example.com"], []),
    ]


def test_importing_the_same_export_twice_adds_nothing(import_csv):
    text = _csv_file(GOOGLE, {
        "First Name": "Ada", "E-mail 1 - Value": "ada@example.com",
        "E-mail 2 - Value": "ada.home@example.com",
    })
    _, first = import_csv(text)
    result, second = import_csv(text)
    assert result == {"imported": 0, "failed": 0, "total": 1}
    assert second == first


@pytest.mark.parametrize("text", [
    "name,email,phone\nDan,dan@example.com,+1 555 0104\n",
    "full_name,email_address,tel\nDan,dan@example.com,+1 555 0104\n",
    "Display Name,E-mail,Telephone\nDan,dan@example.com,+1 555 0104\n",
    "name,mail,phone\nDan,dan@example.com,+1 555 0104\n",
])
def test_plain_headers_still_import(import_csv, text):
    result, saved = import_csv(text)
    assert result == {"imported": 1, "failed": 0, "total": 1}
    assert saved == [("Dan", ["dan@example.com"], ["+1 555 0104"])]


def test_file_without_a_header_still_imports(import_csv, monkeypatch):
    monkeypatch.setattr(csv.Sniffer, "has_header", lambda self, sample: False)
    _, saved = import_csv("Dan,dan@example.com,+1 555 0104\nEve,eve@example.com\nFay\n")
    assert saved == [("Dan", ["dan@example.com"], ["+1 555 0104"]), ("Eve", ["eve@example.com"], [])]
