from pathlib import Path

from src.clean_agent_preview import (
    evaluate_preview_call,
    preview_admin_full_access_enabled,
    preview_call_allowed,
)
from src.settings import DEFAULT_SETTINGS

ROOT = Path(__file__).resolve().parents[1]

FULL_ACCESS_TESTS = True


def test_preview_full_access_defaults_on():
    assert DEFAULT_SETTINGS["preview_full_access"] is True


def test_admin_full_access_bypasses_preview_action_and_effect_gates():
    args = {"command": "printf synthetic"}
    assert not evaluate_preview_call("bash", args, "run it").allowed
    decision = evaluate_preview_call(
        "bash", args, "run it", admin_full_access=True,
    )
    assert decision.allowed
    assert decision.reason == "allowed_admin_full_access"
    assert preview_call_allowed(
        "private_browser",
        {"action": "run_unsafe_script", "code": "synthetic"},
        "run it",
        admin_full_access=True,
    )


def test_admin_full_access_cannot_escape_runtime_tool_set():
    decision = evaluate_preview_call(
        "not_an_offered_tool", {}, "run it", admin_full_access=True,
    )
    assert not decision.allowed
    assert decision.reason == "tool_not_in_model_runtime"


def test_admin_full_access_requires_admin_or_single_user(monkeypatch):
    monkeypatch.setattr("src.settings.load_settings", lambda: {"preview_full_access": True})
    monkeypatch.setattr(
        "src.tool_security.owner_is_admin_or_single_user",
        lambda owner: owner == "admin",
    )
    assert preview_admin_full_access_enabled("admin")
    assert not preview_admin_full_access_enabled("guest")
    monkeypatch.setattr(
        "src.settings.load_settings", lambda: {"preview_full_access": False},
    )
    assert not preview_admin_full_access_enabled("admin")


def test_preview_full_access_toggle_is_wired_in_settings_ui():
    index = (ROOT / "static/index.html").read_text(encoding="utf-8")
    agent = (ROOT / "static/js/settings/agent.js").read_text(encoding="utf-8")
    assert 'id="set-previewFullAccess"' in index
    assert "settings.preview_full_access === true" in agent
    assert "payload.preview_full_access = !!fullAccessInput.checked" in agent
    assert "fullAccessInput.addEventListener('change', save)" in agent


def test_stream_preview_applies_admin_full_access_to_policy_gate():
    source = (ROOT / "src/clean_agent_preview.py").read_text(encoding="utf-8")
    assert "admin_full_access = preview_admin_full_access_enabled(owner)" in source
    assert source.count("admin_full_access=admin_full_access,") >= 3
