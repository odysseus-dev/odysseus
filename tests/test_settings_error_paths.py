"""Settings defaults for absent stores and fail-closed reads for damaged stores."""

import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

_TMP = Path(tempfile.mkdtemp(prefix="odysseus-settings-test-"))
os.environ.setdefault("DATA_DIR", str(_TMP))
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_TMP / 'app.db'}")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def _fresh_load(settings_path, content=None):
    """Write content to settings_path, clear cache, and call load_settings()."""
    import src.settings as s

    if content is not None:
        settings_path.write_text(content, encoding="utf-8")

    # Force cache invalidation so each test reads fresh from disk.
    s._settings_cache = None
    with patch.object(s, "SETTINGS_FILE", str(settings_path)):
        return s.load_settings()


def test_missing_file_returns_defaults(tmp_path):
    """FileNotFoundError → defaults, no crash."""
    import src.settings as s
    missing = tmp_path / "nonexistent_settings.json"
    s._settings_cache = None
    with patch.object(s, "SETTINGS_FILE", str(missing)):
        result = s.load_settings()
    assert isinstance(result, dict)
    assert result == {**s.DEFAULT_SETTINGS, **result}  # superset of defaults


@pytest.mark.parametrize(
    ("content", "error"),
    [("{not valid json", "JSONDecodeError"), ("[1, 2, 3]", "ValueError")],
    ids=["corrupt-json", "wrong-root-type"],
)
def test_invalid_store_is_refused_and_preserved(tmp_path, content, error):
    from core.optional_json import OptionalJSONError

    settings_path = tmp_path / "settings.json"
    with pytest.raises(OptionalJSONError, match=error):
        _fresh_load(settings_path, content=content)
    assert settings_path.read_text(encoding="utf-8") == content


def test_permission_error_refuses_unreadable_store(tmp_path):
    from core.optional_json import OptionalJSONError

    settings_path = tmp_path / "settings.json"
    content = '{"theme": "dark"}'
    settings_path.write_text(content, encoding="utf-8")
    open_file = os.open

    def deny_settings_read(path, *args, **kwargs):
        if path == settings_path:
            raise PermissionError("Permission denied")
        return open_file(path, *args, **kwargs)

    with patch("core.optional_json.os.open", side_effect=deny_settings_read):
        with pytest.raises(OptionalJSONError, match="PermissionError"):
            _fresh_load(settings_path)
    assert settings_path.read_text(encoding="utf-8") == content


def test_valid_settings_merged_with_defaults(tmp_path):
    """Valid file → custom values merged over defaults."""
    import src.settings as s
    result = _fresh_load(
        tmp_path / "settings.json",
        content=json.dumps({"theme": "dark", "web_search_enabled": True}),
    )
    assert result["theme"] == "dark"
    assert result["web_search_enabled"] is True
    # Defaults still present for keys not in file.
    for key in s.DEFAULT_SETTINGS:
        assert key in result
