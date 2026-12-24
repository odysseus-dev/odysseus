"""Settings pages open on an installation where nothing was set up yet."""
from unittest import mock

import pytest
from fastapi import HTTPException

from routes import email_routes, font_routes


def endpoint(router, path):
    return next(route.endpoint for route in router.routes if route.path == path and "GET" in route.methods)


@pytest.fixture
def config(monkeypatch):
    monkeypatch.setattr(email_routes, "_load_settings", lambda: {"email_translate_language": "Dutch"})
    monkeypatch.setattr(email_routes, "_assert_owns_account", lambda *args: None)
    get = endpoint(email_routes.setup_email_routes(), "/api/email/config")

    async def ask(error, account_id=None):
        with mock.patch.object(email_routes, "_get_email_config", side_effect=error):
            return await get(account_id=account_id, owner="alice")

    return ask


@pytest.mark.asyncio
async def test_email_preferences_do_not_need_an_account(config):
    answer = await config(email_routes.EmailNotConfiguredError("none"))
    assert answer["email_translate_language"] == "Dutch"
    assert (answer["imap_password"], answer["smtp_password"], answer.get("imap_host")) == ("", "", None)


@pytest.mark.asyncio
async def test_a_missing_account_and_a_failed_lookup_are_told_apart(config):
    missing = email_routes.EmailNotConfiguredError("Email account not found")
    with pytest.raises(HTTPException) as gone:
        await config(missing, account_id="old")
    assert gone.value.status_code == 404
    failed = email_routes.EmailNotConfiguredError("Email account lookup unavailable")
    failed.__cause__ = RuntimeError("database is locked")
    for account_id in (None, "old"):
        with pytest.raises(HTTPException) as unavailable:
            await config(failed, account_id=account_id)
        assert unavailable.value.status_code == 503


@pytest.mark.asyncio
async def test_no_font_folder_means_no_fonts(monkeypatch, tmp_path):
    folder = tmp_path / "custom"
    monkeypatch.setattr(font_routes, "CUSTOM_FONTS_DIR", str(folder))
    fonts = endpoint(font_routes.setup_font_routes(), "/api/fonts/custom")
    assert await fonts() == {"fonts": {}}
    assert not folder.exists()
    folder.mkdir()
    (folder / "JetBrainsMono-Regular.woff2").write_bytes(b"")
    assert list((await fonts())["fonts"]) == ["JetBrains Mono"]
