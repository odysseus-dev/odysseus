import asyncio
import json


def test_a_missing_email_account_says_how_to_add_one():
    import app
    from routes.email.email_helpers import EmailNotConfiguredError
    handler = app.app.exception_handlers[EmailNotConfiguredError]
    response = asyncio.run(handler(None, EmailNotConfiguredError("No email account is configured for this owner")))
    assert response.status_code == 409
    assert "Settings > Integrations" in json.loads(response.body)["detail"]
