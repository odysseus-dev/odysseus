import asyncio

from routes.chat_helpers import (
    _parse_followup_questions,
    add_browser_followup,
    followups_enabled,
    generate_followups,
)


def test_followups_can_be_disabled(monkeypatch):
    monkeypatch.setenv("ODYSSEUS_SPEC_FOLLOWUPS", "off")
    assert followups_enabled() is False
    monkeypatch.setenv("ODYSSEUS_SPEC_FOLLOWUPS", "1")
    assert followups_enabled() is True


def test_parse_followup_questions_cleans_and_dedupes():
    raw = "1. How do these models compare?\n- How do these models compare?\n2. What should I try next"
    assert _parse_followup_questions(raw) == [
        "How do these models compare?",
        "What should I try next?",
    ]


def test_browser_followup_is_only_added_for_non_browser_turns():
    items = [{"text": "How do these models compare?"}]
    result = add_browser_followup(items, {"tool_events": []})
    assert result[-1] == {"text": "Use Browser", "action": "browser"}

    used = {"tool_events": [{"tool": "mcp__browser__private_browser"}]}
    assert add_browser_followup(items, used) == items


async def test_generate_followups_uses_search_context(monkeypatch):
    calls = {}

    async def fake_call(url, model, messages, **kwargs):
        calls.update(url=url, model=model, messages=messages, **kwargs)
        return "How do these models compare?\nWhat should I try next?"

    monkeypatch.setattr("src.llm_core.llm_call_async", fake_call)

    class Session:
        endpoint_url = "http://127.0.0.1:8000/v1"
        model = "test-model"
        headers = None

    result = await generate_followups(
        Session(),
        "compare models",
        [{"title": "Model guide", "snippet": "A comparison", "url": "https://example.test"}],
    )

    assert [item["text"] for item in result] == [
        "How do these models compare?",
        "What should I try next?",
    ]
    assert "Model guide" in calls["messages"][1]["content"]
    assert calls["thinking_mode"] == "off"


def test_generate_followups_fails_open_without_sources(monkeypatch):
    async def fail_if_called(*args, **kwargs):
        raise AssertionError("model should not be called")

    monkeypatch.setattr("src.llm_core.llm_call_async", fail_if_called)
    assert asyncio.run(generate_followups(object(), "q", [])) == []
