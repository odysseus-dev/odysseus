import json
import sys
import types
from unittest.mock import MagicMock

import pytest

from tests.helpers.cli_loader import load_script


def _load_cli(monkeypatch):
    routes = types.ModuleType("routes.contacts_routes")
    routes._get_carddav_config = MagicMock()
    routes._fetch_contacts = MagicMock()
    routes._create_contact = MagicMock()
    monkeypatch.setitem(sys.modules, "routes.contacts_routes", routes)
    return load_script("odysseus-contacts")


def test_contact_rows_skips_invalid_rows(monkeypatch):
    cli = _load_cli(monkeypatch)

    assert cli._contact_rows([
        {"name": "Ada", "email": "ada@example.test"},
        "bad-row",
        None,
    ]) == [{"name": "Ada", "email": "ada@example.test"}]


@pytest.mark.parametrize("query,expected", [
    ("WORK@", ["One"]),
    ("alias@EX", ["One"]),
    ("@example.test", ["One", "Two"]),
    ("oNe", ["One"]),
    ("legacy@", ["Two"]),
    ("unlisted", []),
    ("", ["One", "Two", "Three"]),
])
def test_search_by_name_or_any_address(monkeypatch, capsys, query, expected):
    cli = _load_cli(monkeypatch)
    cli._get_carddav_config.return_value = {"url": "https://contacts.example.test"}
    contacts = [
        {"name": "One", "emails": ["work@example.test", "Alias@example.test"]},
        {"name": "Two", "email": "legacy@example.test"},
        {"name": "Three", "emails": []},
    ]
    cli._fetch_contacts.return_value = contacts
    args = cli._build_parser().parse_args(["search", query])
    args.func(args)

    assert json.loads(capsys.readouterr().out) == [c for c in contacts if c["name"] in expected]


def test_contact_search_skips_malformed_addresses(monkeypatch):
    cli = _load_cli(monkeypatch)

    assert cli._matches_contact({"emails": [None, 42, "work@example.test"]}, "work@")
    assert not cli._matches_contact({"emails": {"work@example.test": True}}, "work@")
