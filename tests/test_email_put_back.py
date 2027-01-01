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


@pytest.mark.asyncio
@pytest.mark.parametrize("moved", [2, 0])
async def test_putting_many_emails_back(monkeypatch, moved):
    monkeypatch.setenv("ODYSSEUS_MCP_EMAIL_OWNER", "sam")
    monkeypatch.setattr(email_server, "_change_account_error", lambda name, arguments: None)
    calls = []

    def move(uids, source, target, **options):
        calls.append((uids, source, target, options["role"]))
        return moved

    monkeypatch.setattr(email_server, "_bulk_move", move)
    text = (await email_server.call_tool("bulk_email", {"action": "unarchive", "uids": ["7", "8"]}))[0].text
    assert calls == [(["7", "8"], "Archive", "INBOX", "inbox")]
    assert ("moved back to the inbox" in text) if moved else (
        text.startswith("Error: Failed to unarchive") and "folder=Archive" in text)
