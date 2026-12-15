from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "static" / "js" / "emailLibrary" / "attachments.js"


def test_mobile_attachment_download_does_not_open_a_blank_tab():
    source = SRC.read_text(encoding="utf-8")
    assert "window.open(url, '_blank')" not in source
    assert source.count("a.href = url") >= 2
    assert "a.download = name" in source
    assert "a.download = `email-${uid}-attachments.zip`" in source
