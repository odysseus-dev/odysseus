"""Blocked senders belong to an account: they move with its name and go with it."""
import json

import pytest

from routes.email import email_routes
from tests.test_account_delete_upload_file_purge import _make_client, _make_db, _make_handler


@pytest.fixture
def accounts(tmp_path, monkeypatch):
    _make_db(tmp_path, monkeypatch)
    monkeypatch.setattr("routes.email.email_helpers.SCHEDULED_DB", tmp_path / "scheduled.db")
    monkeypatch.setattr(email_routes, "_blocked_senders_file", lambda: tmp_path / "blocked.json")
    client, _manager = _make_client(tmp_path, _make_handler(tmp_path))
    email_routes._add_blocked_sender("alice", "spam@example.com", "too many")
    email_routes._add_blocked_sender("bob", "other@example.com")
    return client, tmp_path / "blocked.json"


def test_they_follow_a_rename(accounts):
    client, _path = accounts
    # Left behind by an earlier account of that name.
    email_routes._add_blocked_sender("carol", "stranger@example.com")

    response = client.put("/api/auth/users/alice/rename", json={"username": "carol"})

    assert response.status_code == 200, response.text
    assert email_routes._blocked_sender_addresses("carol") == {"spam@example.com"}
    assert email_routes._blocked_sender_addresses("alice") == set()
    assert email_routes._blocked_sender_addresses("bob") == {"other@example.com"}


def test_a_new_account_does_not_inherit_them(accounts):
    client, path = accounts

    response = client.request("DELETE", "/api/auth/users", json={"username": "alice"})

    assert response.status_code == 200, response.text
    assert list(json.loads(path.read_text(encoding="utf-8"))["owners"]) == ["bob"]


def test_a_failed_removal_is_reported_and_can_be_retried(accounts, monkeypatch):
    client, path = accounts

    def refuse(payload):
        raise PermissionError("read-only")

    with monkeypatch.context() as patch:
        patch.setattr(email_routes, "_write_blocked_senders_payload", refuse)
        failed = client.request("DELETE", "/api/auth/users", json={"username": "alice"})
    assert failed.status_code == 500 and "blocked_senders" in failed.json()["detail"]

    assert client.request("DELETE", "/api/auth/users", json={"username": "alice"}).status_code == 200
    assert "alice" not in json.loads(path.read_text(encoding="utf-8"))["owners"]
