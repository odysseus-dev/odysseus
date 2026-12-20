from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_renderer_default_export_exposes_followup_builder():
    src = (ROOT / "static" / "js" / "chatRenderer.js").read_text()
    default_export = src.split("const chatRenderer = {", 1)[1]
    assert "buildFollowups," in default_export


def test_clean_preview_emits_search_sources_for_followups():
    src = (ROOT / "src" / "clean_agent_preview.py").read_text()
    assert "discovered_source_details = []" in src
    assert "'type': 'web_sources'" in src
    assert "'acquisition': 'web_search'" in src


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
    assert "payload.followup_suggestions = !!followupInput.checked" in agent
    assert "followupInput.addEventListener('change', save)" in agent

    defaults = (ROOT / "src" / "settings.py").read_text()
    assert '"followup_suggestions": True' in defaults

    helpers = (ROOT / "routes" / "chat_helpers.py").read_text()
    assert 'get_setting("followup_suggestions", True)' in helpers
