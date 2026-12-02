"""Agent-side preference writes must not revert a concurrent Settings save.

The agent's set_theme and create_theme actions and the scheduled Cookbook
serve loaded the user's whole preference record, changed a few keys in that
copy, and wrote the whole copy back. A Settings save that landed in between
was silently reverted. These tests run each writer against the real
preference store with a Settings save forced into that window.
"""
import asyncio
import json

import httpx
import pytest

import routes.prefs_routes as prefs_routes
from tests.helpers.prefs_race import SettingsSaveRace


SETTINGS_SAVE = {"language": "pt", "added_in_settings": 1}


@pytest.fixture
def prefs_file(tmp_path, monkeypatch):
    path = tmp_path / "user_prefs.json"
    path.write_text(json.dumps({
        "_users": {
            "alice": {
                "theme": {"name": "light"},
                "custom-themes": {"mine": {"bg": "#000000"}},
                "language": "en",
            },
            "bob": {"theme": {"name": "paper"}},
        }
    }), encoding="utf-8")
    monkeypatch.setattr(prefs_routes, "PREFS_FILE", str(path))
    return path


def _alice(prefs_file):
    return json.loads(prefs_file.read_text(encoding="utf-8"))["_users"]["alice"]


def _race_every_read(prefs_file, monkeypatch, run, check):
    """Force a Settings save in after each store read ``run`` makes.

    A writer may read the store more than once (an unlocked read for its
    snapshot, then a locked read inside the save), so every read is raced in
    turn and the Settings save must survive all of them.
    """
    initial = prefs_file.read_text(encoding="utf-8")
    reads = 0
    real_load = prefs_routes._load

    def counting_load():
        nonlocal reads
        reads += 1
        return real_load()

    monkeypatch.setattr(prefs_routes, "_load", counting_load)
    run()
    monkeypatch.setattr(prefs_routes, "_load", real_load)
    assert reads, "the writer never read the preference store"

    for after_read in range(1, reads + 1):
        prefs_file.write_text(initial, encoding="utf-8")
        with monkeypatch.context() as m:
            race = SettingsSaveRace(
                prefs_routes, prefs_file, m,
                user="alice", updates=SETTINGS_SAVE, after_read=after_read,
            )
            result = run()
            race.finish()
        check(result, _alice(prefs_file))


def test_agent_set_theme_keeps_a_concurrent_settings_save(prefs_file, monkeypatch):
    from src.ai_interaction import do_ui_control

    def check(result, alice):
        assert result.get("ui_event") == "set_theme"
        assert alice["theme"] == {"name": "dark"}
        assert alice["language"] == "pt"
        assert alice["added_in_settings"] == 1
        assert alice["custom-themes"] == {"mine": {"bg": "#000000"}}

    _race_every_read(
        prefs_file, monkeypatch,
        lambda: asyncio.run(do_ui_control("set_theme dark", owner="alice")),
        check,
    )


def test_agent_create_theme_keeps_a_concurrent_settings_save(prefs_file, monkeypatch):
    from src.ai_interaction import do_ui_control

    def check(result, alice):
        assert "error" not in result, result
        assert alice["theme"]["name"] == result["theme_name"]
        assert set(alice["custom-themes"]) == {"mine", result["theme_name"]}
        assert alice["language"] == "pt"
        assert alice["added_in_settings"] == 1

    _race_every_read(
        prefs_file, monkeypatch,
        lambda: asyncio.run(do_ui_control(
            "create_theme Ocean #001122 #ffffff #112233 #223344 #334455",
            owner="alice",
        )),
        check,
    )


class _ServeResponse:
    content = b"{}"

    def json(self):
        return {"ok": True, "session_id": "tmux-1", "endpoint_id": "ep-served"}


async def _fake_post(self, *_args, **_kwargs):
    return _ServeResponse()


def test_scheduled_serve_default_keeps_a_concurrent_settings_save(prefs_file, tmp_path, monkeypatch):
    from src import builtin_actions
    import core.database
    import src.settings

    def no_db():
        raise RuntimeError("no database in this test")

    state_path = tmp_path / "cookbook_state.json"
    state_path.write_text(json.dumps({"env": {"servers": [{"name": "gpu-box", "host": "gpu-box"}]}}), encoding="utf-8")
    monkeypatch.setattr(builtin_actions, "COOKBOOK_STATE_FILE", str(state_path))
    monkeypatch.setattr(httpx.AsyncClient, "post", _fake_post)
    monkeypatch.setattr(core.database, "SessionLocal", no_db)
    monkeypatch.setattr(src.settings, "load_settings", lambda: {})
    monkeypatch.setattr(src.settings, "save_settings", lambda _settings: None)

    def serve():
        state_path.write_text(json.dumps({"env": {"servers": [{"name": "gpu-box", "host": "gpu-box"}]}}), encoding="utf-8")
        return asyncio.run(builtin_actions.action_cookbook_serve(
            owner="alice",
            task_name="serve",
            command=json.dumps({"repo_id": "org/model", "cmd": "llama-server --port 8080", "host": "gpu-box"}),
        ))

    def check(result, alice):
        message, ok = result
        assert ok is True, message
        assert alice["default_endpoint_id"] == "ep-served"
        assert alice["default_model"] == "org/model"
        assert alice["utility_endpoint_id"] == "ep-served"
        assert alice["language"] == "pt"
        assert alice["added_in_settings"] == 1

    _race_every_read(prefs_file, monkeypatch, serve, check)
