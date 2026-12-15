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
