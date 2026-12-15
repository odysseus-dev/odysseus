import pytest
from email.mime.multipart import MIMEMultipart

from routes.email import email_helpers


def test_missing_staged_attachment_fails_instead_of_sending_without_it(tmp_path, monkeypatch):
    monkeypatch.setattr(email_helpers, "COMPOSE_UPLOADS_DIR", tmp_path)
    with pytest.raises(FileNotFoundError, match="report.pdf"):
        email_helpers._attach_compose_uploads(MIMEMultipart("mixed"), ["deadbeef_report.pdf"])
