"""Every account may use its own email, calendar, tasks and memory, and nobody else's."""
import pytest

from src import tool_security
from src.tool_capabilities import call_needs_admin, tool_needs_admin


@pytest.fixture
def accounts(monkeypatch):
    class Auth:
        is_configured = True

        def is_admin(self, name):
            return name == "admin"

        def get_user_created_stamp(self, name):
            return 1.0 if name in {"admin", "sam", "kim"} else None

    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setattr("core.auth.AuthManager", Auth)


OWN = ["manage_calendar", "manage_tasks", "manage_memory", "list_emails", "mcp__email__send_email"]
ADMIN = ["bash", "read_file", "manage_settings", "manage_contact", "app_api", "vault_get",
         "mcp__other__send_email", "mcp__email__unknown", "mcp__email__manage_calendar"]


@pytest.mark.parametrize("tool", OWN)
def test_an_account_may_use_its_own_records(accounts, tool):
    assert not tool_security.is_tool_blocked_for_owner(tool, "sam")
    assert not call_needs_admin(tool, '{"action": "list"}', "sam")
    assert tool not in tool_security.blocked_tools_for_owner("sam")


@pytest.mark.parametrize("tool", ADMIN)
def test_the_rest_stays_with_administrators(accounts, tool):
    assert tool_security.is_tool_blocked_for_owner(tool, "sam")
    assert call_needs_admin(tool, "{}", "sam")
    assert not tool_security.is_tool_blocked_for_owner(tool, "admin")


@pytest.mark.parametrize("owner", [None, "", "  ", "deleted", "internal-tool", "api", "__odysseus_local__"])
@pytest.mark.parametrize("tool", OWN)
def test_without_a_real_account_everything_stays_blocked(accounts, tool, owner):
    assert tool_security.is_tool_blocked_for_owner(tool, owner)
    assert call_needs_admin(tool, "{}", owner)


@pytest.mark.parametrize("tool", OWN)
def test_api_tokens_keep_their_limits(tool):
    bare = tool.removeprefix("mcp__email__")
    assert bare in tool_security.delegated_credential_blocked_tools()
    assert tool_needs_admin(tool, "{}")


def test_old_mail_summaries_are_not_shown_to_another_account(accounts, monkeypatch, tmp_path):
    import sqlite3
    from mcp_servers import email_server

    cache = tmp_path / "email_cache.db"
    with sqlite3.connect(cache) as db:
        db.execute("CREATE TABLE email_ai (subject, sender, summary, suggested_reply)")
        db.execute("INSERT INTO email_ai VALUES ('Hello', 'ann@example.com', 'private', '')")
    monkeypatch.setattr(email_server, "_load_config", lambda account=None: {"cache_db": str(cache)})
    for owner, expected in (("admin", ["Hello"]), ("sam", [])):
        token = email_server._CURRENT_OWNER.set(owner)
        try:
            assert list(email_server._get_cached_summaries()) == expected
        finally:
            email_server._CURRENT_OWNER.reset(token)
