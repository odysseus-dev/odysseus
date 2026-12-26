import pytest
from src import settings


def test_load_settings_refuses_non_object_json_and_preserves_it(tmp_path, monkeypatch):
    # settings.json can hold credentials: unknown content is never read as
    # defaults, which a later save would write over (docs/session-header-recovery.md).
    from core.optional_json import OptionalJSONError

    settings_file = tmp_path / "settings.json"
    settings_file.write_text("[]", encoding="utf-8")
    monkeypatch.setattr(settings, "SETTINGS_FILE", str(settings_file))
    settings._invalidate_caches()

    with pytest.raises(OptionalJSONError):
        settings.load_settings()
    with pytest.raises(OptionalJSONError):
        settings.is_setting_overridden("default_model")
    with pytest.raises(OptionalJSONError):
        settings.save_settings(dict(settings.DEFAULT_SETTINGS))
    assert settings_file.read_text(encoding="utf-8") == "[]"


def test_load_settings_treats_missing_and_empty_files_as_defaults(tmp_path, monkeypatch):
    settings_file = tmp_path / "settings.json"
    monkeypatch.setattr(settings, "SETTINGS_FILE", str(settings_file))
    settings._invalidate_caches()
    assert settings.load_settings() == settings.DEFAULT_SETTINGS
    settings_file.write_text("  \n", encoding="utf-8")
    settings._invalidate_caches()
    assert settings.load_settings() == settings.DEFAULT_SETTINGS
    assert settings.is_setting_overridden("default_model") is False


def test_load_features_falls_back_for_non_object_json(tmp_path, monkeypatch):
    features_file = tmp_path / "features.json"
    features_file.write_text("[]", encoding="utf-8")
    monkeypatch.setattr(settings, "FEATURES_FILE", str(features_file))
    settings._invalidate_caches()

    assert settings.load_features() == settings.DEFAULT_FEATURES
