"""A refused email change must not read as done."""

import asyncio

import pytest

from mcp_servers import email_server


def call(monkeypatch, name, args, **patches):
    for key, value in patches.items():
        monkeypatch.setattr(email_server, key, value)
    return asyncio.run(email_server.call_tool(name, args))[0].text


@pytest.fixture(autouse=True)
def no_mailbox(monkeypatch):
    monkeypatch.setattr(email_server, "_clear_email_list_cache", lambda: None)
    monkeypatch.setattr(email_server, "_read_accounts_from_db", lambda: [])
    monkeypatch.setattr(email_server, "_mcp_owner_required", lambda rows: False)


def test_mark_all_as_read_selects_the_unread_ones(monkeypatch):
    seen = {}
    text = call(monkeypatch, "bulk_email", {"action": "mark_read", "all_unread": True},
                _search_uids=lambda *a, **k: ["3", "4"],
                _bulk_set_flag=lambda uids, *a, **k: seen.update(uids=uids) or len(uids))
    assert seen["uids"] == ["3", "4"] and text.startswith("Done")


@pytest.mark.parametrize("action", ["delete", "archive", "junk", "mark_read", "mark_unread"])
def test_nothing_selected_is_an_error(monkeypatch, action):
    def untouched(*args, **kwargs):
        raise AssertionError("no email was selected")

    text = call(monkeypatch, "bulk_email", {"action": action},
                _search_uids=untouched, _bulk_set_flag=untouched, _bulk_move=untouched)
    assert text.startswith("Error:") and "nothing changed" in text


def test_failed_changes_are_errors(monkeypatch):
    assert call(monkeypatch, "bulk_email", {"action": "mark_read", "uids": ["9"]},
                _bulk_set_flag=lambda *a, **k: 0).startswith("Error:")


@pytest.mark.parametrize("selector", ["default", "Work <me@example.org>", "work <ME@example.org>", None])
def test_account_names_from_our_own_messages_work(selector):
    rows = [{"id": "a", "name": "Home", "imap_user": "home@example.org", "is_default": False},
            {"id": "b", "name": "Work", "imap_user": "me@example.org", "is_default": True}]
    assert email_server._resolve_account_from_rows(rows, selector)["id"] == "b"
