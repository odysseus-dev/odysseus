import pytest

from mcp_servers import email_server


@pytest.mark.asyncio
@pytest.mark.parametrize("moved", [True, False])
async def test_putting_an_email_back_says_what_to_do(monkeypatch, moved):
    monkeypatch.setenv("ODYSSEUS_MCP_EMAIL_OWNER", "sam")
    monkeypatch.setattr(email_server, "_change_account_error", lambda name, arguments: None)
    monkeypatch.setattr(email_server, "_unarchive_email", lambda uid, folder, account=None: moved)
    result = await email_server.call_tool(
        "manage_email_state", {"action": "unarchive", "uid": "38", "folder": "INBOX"})
    text = result[0].text
    if moved:
        assert text == "Moved UID 38 back to the inbox"
    else:
        assert "Failed to unarchive" in text and "new UID" in text and "folder=Archive" in text
