from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_renderer_default_export_exposes_followup_builder():
    src = (ROOT / "static" / "js" / "chatRenderer.js").read_text()
    default_export = src.split("const chatRenderer = {", 1)[1]
    assert "buildFollowups," in default_export


def test_canonical_runtime_emits_search_sources_for_followups():
    src = (ROOT / "src" / "agent_runtime" / "canonical_results.py").read_text()
    assert "'type': 'web_sources'" in src
    assert "result['web_sources']" in src


def test_chat_consumes_followup_event_and_renders_chips():
    src = (ROOT / "static" / "js" / "chat.js").read_text()
    assert "json.type === 'followups'" in src
    assert "chatRenderer.buildFollowups(_followupsData)" in src
    assert "closest?.('.followup-chip')" in src


def test_non_search_turns_get_model_suggestions_and_a_search_chip():
    routes = (ROOT / "routes" / "chat_routes.py").read_text()
    assert routes.count("add_search_followup(") == 2
    assert routes.count("add_browser_followup(") == 4
    assert routes.count("await generate_answer_followups(") == 2

    renderer = (ROOT / "static" / "js" / "chatRenderer.js").read_text()
    assert "s.action === 'search'" in renderer
    assert "Search the web for more information about this." in renderer
    assert "searchIcon" in renderer
    assert "style=\"--i:" in renderer

    helpers = (ROOT / "routes" / "chat_helpers.py").read_text()
    assert 'BROWSER_FOLLOWUP_TEXT = "Browse"' in helpers

    css = (ROOT / "static" / "css" / "03-agent-chat.css").read_text()
    assert "@keyframes followup-chip-in" in css
    assert "animation-delay: calc(var(--i, 0) * 70ms)" in css


def test_followup_setting_is_wired_through_agent_tools():
    index = (ROOT / "static" / "index.html").read_text()
    assert 'id="set-followupSuggestions"' in index
    assert "Follow-up suggestions" in index

    agent = (ROOT / "static" / "js" / "settings" / "agent.js").read_text()
    assert "settings.followup_suggestions !== false" in agent
    assert "saveField({ followup_suggestions: !!followupInput.checked });" in agent
    assert "followupInput.addEventListener('change', function () {" in agent

    defaults = (ROOT / "src" / "settings.py").read_text()
    assert '"followup_suggestions": True' in defaults

    helpers = (ROOT / "routes" / "chat_helpers.py").read_text()
    assert 'get_setting("followup_suggestions", True)' in helpers


def test_followup_helpers_parse_and_respect_setting(monkeypatch):
    from routes import chat_helpers

    monkeypatch.delenv("ODYSSEUS_SPEC_FOLLOWUPS", raising=False)
    monkeypatch.setattr("src.settings.get_setting", lambda key, default=None: True if key == "followup_suggestions" else default)
    assert chat_helpers.followups_enabled() is True

    parsed = chat_helpers._parse_followup_questions("1. What else changed in the release\n- How does it compare?\nshort", limit=3)
    assert parsed == ["What else changed in the release?", "How does it compare?"]

    chips = chat_helpers.add_browser_followup(
        chat_helpers.add_search_followup([{"text": "Explain more?"}], {}),
        {},
    )
    assert [c["action"] for c in chips if "action" in c] == ["search", "browser"]

    # Turning the setting off suppresses follow-up chips.
    monkeypatch.setattr("src.settings.get_setting", lambda key, default=None: False if key == "followup_suggestions" else default)
    assert chat_helpers.followups_enabled() is False
    assert chat_helpers.add_search_followup([], {}) == []


def test_turn_attachments_stages_copies_and_cleans_up(tmp_path, monkeypatch):
    from src.constants import AGENT_ISOLATED_TMP_DIRNAME, WORKSPACE_MOUNT
    from src.turn_attachments import staged_attachments
    from src import tool_execution

    ws = tmp_path / "ws"
    ws.mkdir()
    src_file = tmp_path / "notes.txt"
    src_file.write_text("attachment body", encoding="utf-8")
    monkeypatch.setattr(tool_execution, "vet_workspace", lambda path: str(ws))

    staged_dir = None
    with staged_attachments([{"id": "f1", "name": "notes.txt", "path": str(src_file)}], str(ws)) as items:
        assert len(items) == 1
        assert items[0]["path"].startswith(f"{WORKSPACE_MOUNT}/{AGENT_ISOLATED_TMP_DIRNAME}/attached-")
        rel = items[0]["path"].removeprefix(f"{WORKSPACE_MOUNT}/")
        copied = ws / rel
        assert copied.read_text(encoding="utf-8") == "attachment body"
        staged_dir = copied.parent

    assert staged_dir is not None and not staged_dir.exists()
