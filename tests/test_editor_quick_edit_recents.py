from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
EDITOR = ROOT / "static/js/galleryEditor.js"
QUICK_EDIT = ROOT / "static/js/editor/quick-edit/quick-edit.js"


def test_recent_prompt_helpers_exist():
    src = QUICK_EDIT.read_text(encoding="utf-8")
    assert "_AI_RECENT_KEY = 'ge-ai-command-recent'" in src
    assert "const _getRecentPrompts = () => {" in src
    assert "const _pushRecentPrompt = (prompt) => {" in src
    # Most-recent-first, de-duplicated (case-insensitive), capped.
    assert "_AI_RECENT_MAX = 8" in src
    assert "v.toLowerCase() !== p.toLowerCase()" in src
    assert "list.unshift(p);" in src
    assert "list.slice(0, _AI_RECENT_MAX)" in src


def test_empty_input_shows_no_suggestion_list():
    src = QUICK_EDIT.read_text(encoding="utf-8")
    block = src[src.index("const renderSuggestions = () => {"):]
    block = block[:block.index("const pickSuggestion")]
    assert "if (!input.value.trim()) {" in block
    assert "hideSuggestions();" in block
    assert "_AI_EXAMPLE_PROMPTS" not in src
    assert "Recent prompt" not in src


def test_arrow_keys_recall_recent_prompts_like_a_terminal():
    src = QUICK_EDIT.read_text(encoding="utf-8")
    assert "const recallPromptHistory = (dir) => {" in src
    assert "if ((historyIndex !== -1 || !input.value.trim()) && (e.key === 'ArrowUp' || e.key === 'ArrowDown')) {" in src
    assert "const next = historyIndex + (dir < 0 ? 1 : -1);" in src
    assert "input.value = recents[historyIndex];" in src
    assert "input.value = historyDraft;" in src


def test_submitting_a_prompt_records_it_as_recent():
    src = QUICK_EDIT.read_text(encoding="utf-8")
    assert "_pushRecentPrompt(input.value);" in src
    # It must be recorded right before the job is enqueued.
    idx = src.index("form.addEventListener('submit'")
    block = src[idx:idx + 400]
    assert "_pushRecentPrompt(input.value);" in block
    assert "enqueueQuickEditJob(input.value, false);" in block
