import asyncio

from routes.chat_helpers import (
    _parse_followup_questions,
    add_browser_followup,
    add_search_followup,
    followups_enabled,
    generate_followups,
    generate_answer_followups,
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
    assert result[-1] == {"text": "Browse", "action": "browser"}

    used = {"tool_events": [{"tool": "mcp__browser__private_browser"}]}
    assert add_browser_followup(items, used) == items


def test_search_followup_is_only_added_for_non_search_turns(monkeypatch):
    monkeypatch.setenv("ODYSSEUS_SPEC_FOLLOWUPS", "1")
    result = add_search_followup([], {"tool_events": []})
    assert result == [{"text": "Search", "action": "search"}]

    searched = {"tool_events": [{"tool": "mcp__web__web_search"}]}
    assert add_search_followup([], searched) == []

    browsed = {"tool_events": [{"tool": "mcp__browser__private_browser"}]}
    assert add_search_followup([], browsed) == []

    existing = [{"text": "What should I search next?"}]
    assert add_search_followup(existing, {"tool_events": []}) == existing


def test_browse_followup_can_stand_alone_and_respects_disabled_setting(monkeypatch):
    monkeypatch.setenv("ODYSSEUS_SPEC_FOLLOWUPS", "1")
    assert add_browser_followup([], {"tool_events": []}) == [
        {"text": "Browse", "action": "browser"}
    ]
    monkeypatch.setenv("ODYSSEUS_SPEC_FOLLOWUPS", "off")
    assert add_browser_followup([], {"tool_events": []}) == []


def test_search_followup_respects_disabled_setting(monkeypatch):
    monkeypatch.setenv("ODYSSEUS_SPEC_FOLLOWUPS", "off")
    assert add_search_followup([], {"tool_events": []}) == []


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


async def test_generate_answer_followups_uses_the_answer(monkeypatch):
    calls = {}

    async def fake_call(url, model, messages, **kwargs):
        calls.update(url=url, model=model, messages=messages, **kwargs)
        return "How does that work?\nWhat should I try next?"

    monkeypatch.setattr("src.llm_core.llm_call_async", fake_call)

    class Session:
        endpoint_url = "http://127.0.0.1:8000/v1"
        model = "test-model"
        headers = None

    result = await generate_answer_followups(
        Session(),
        "explain the result",
        "A sufficiently detailed answer that gives the model context to work with.",
    )

    assert [item["text"] for item in result] == [
        "How does that work?",
        "What should I try next?",
    ]
    assert "A sufficiently detailed answer" in calls["messages"][1]["content"]
    assert calls["thinking_mode"] == "off"


async def test_generate_answer_followups_skips_trivial_answers(monkeypatch):
    async def fail_if_called(*args, **kwargs):
        raise AssertionError("model should not be called")

    monkeypatch.setattr("src.llm_core.llm_call_async", fail_if_called)
    assert await generate_answer_followups(object(), "q", "ok") == []


async def test_empty_visible_answer_skips_followups_including_resource_confirmation(monkeypatch):
    from routes.chat_helpers import is_empty_visible_answer

    calls = 0

    async def fake_call(*args, **kwargs):
        nonlocal calls
        calls += 1
        return "Should I check again?"

    monkeypatch.setattr("src.llm_core.llm_call_async", fake_call)

    class Session:
        endpoint_url = "http://127.0.0.1:8000/v1"
        model = "test-model"
        headers = None

    fallback = "The model ended without a visible answer."
    confirmed_empty = f"Saved note \"Meeting notes\".\n\n{fallback}"
    incomplete_other_reason = {"can_complete": False, "reason": "Reached the tool call limit"}

    assert is_empty_visible_answer("") is True
    assert is_empty_visible_answer(fallback) is True
    assert is_empty_visible_answer(confirmed_empty, incomplete_other_reason) is True
    assert await generate_answer_followups(Session(), "save a note", fallback) == []
    assert await generate_answer_followups(Session(), "save a note", confirmed_empty) == []
    assert calls == 0

    quoted = f'The fallback text is "{fallback}" when the model outputs nothing.'
    assert is_empty_visible_answer(quoted, {"can_complete": True, "reason": "ok"}) is False
    result = await generate_answer_followups(Session(), "what is the fallback?", quoted)
    assert [item["text"] for item in result] == ["Should I check again?"]
    assert calls == 1


def test_followups_respect_the_persisted_agent_tools_setting(monkeypatch):
    monkeypatch.delenv("ODYSSEUS_SPEC_FOLLOWUPS", raising=False)
    from src import settings as settings_mod

    monkeypatch.setattr(
        settings_mod,
        "get_setting",
        lambda key, default=None: False if key == "followup_suggestions" else default,
    )
    assert followups_enabled() is False
