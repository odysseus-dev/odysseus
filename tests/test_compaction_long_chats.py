"""Long chats stay usable however often their old messages are summarized."""
from types import SimpleNamespace

import pytest

from core.models import ChatMessage
from src import context_compactor as compactor

URL = "http://127.0.0.1:8080/v1"


@pytest.fixture
def summaries(monkeypatch):
    """Answer summary requests with 'Summary 1', 'Summary 2', ... and keep the requests."""
    requests = []

    async def call(url, model, messages, **options):
        requests.append(messages)
        return f"Summary {len(requests)}"

    monkeypatch.setattr(compactor, "llm_call_async", call)
    monkeypatch.setattr(compactor, "resolve_endpoint", lambda *a, **k: (None, None, None))
    monkeypatch.setattr(compactor, "effort_for_call", lambda *a, **k: None)
    monkeypatch.setattr(compactor, "auto_compact_threshold_percent", lambda: 0)
    return requests


def turns(first, last):
    return [
        ChatMessage(role=role, content=f"{word} {n}")
        for n in range(first, last) for role, word in (("user", "Question"), ("assistant", "Answer"))
    ]


def chat(*history):
    return SimpleNamespace(id=None, owner="alice", history=list(history))


def prompt(session):
    return [message.to_dict() for message in session.history]


async def compact(session, context_length, **options):
    messages, _, done = await compactor.maybe_compact(
        session, URL, "m", prompt(session), context_length=context_length, **options)
    assert done
    return messages


def summary_texts(messages):
    return [m["content"].split("\n")[-1] for m in messages if m["role"] == "system"]


@pytest.mark.asyncio
@pytest.mark.parametrize("count", range(2, 9))
async def test_the_kept_messages_start_with_a_user_message(summaries, count):
    session = chat(*turns(0, count), ChatMessage(role="user", content="Now"))
    messages = await compact(session, 100_000)
    for kept in (messages, prompt(session)):
        assert [m["role"] for m in kept][:2] == ["system", "user"]
        assert kept[-1]["content"] == "Now"


@pytest.mark.asyncio
async def test_a_long_tool_exchange_is_kept_or_summarized_as_a_whole(summaries):
    call = {"id": "c", "type": "function", "function": {"name": "f", "arguments": "{}"}}
    history = [
        {"role": "user", "content": "First"}, {"role": "assistant", "content": "Yes"},
        {"role": "user", "content": "Look it up"},
        {"role": "assistant", "content": None, "tool_calls": [call]},
        {"role": "tool", "tool_call_id": "c", "content": "found"},
        {"role": "assistant", "content": "Done"}, {"role": "user", "content": "Now"},
    ]
    messages, _, done = await compactor.maybe_compact(None, URL, "m", history, context_length=100_000)
    assert done
    assert messages[1:] == history[2:]


@pytest.mark.asyncio
async def test_a_small_window_holds_one_summary(summaries):
    session = chat(*turns(0, 6))
    for n in range(1, 5):
        messages = await compact(session, 8192)
        assert summary_texts(messages) == summary_texts(prompt(session)) == [f"Summary {n}"]
        session.history += turns(6 * n, 6 * n + 6)
    assert "Summary 3" in summaries[3][1]["content"]
    assert "replaces it" in summaries[3][0]["content"] and "replaces it" not in summaries[0][0]["content"]
    answered = [m.content for m in session.history if m.role == "user"]
    assert session.history[0].metadata["summarized_count"] + 2 * len(answered) == 60


@pytest.mark.asyncio
async def test_a_large_window_keeps_every_summary(summaries):
    session = chat(*turns(0, 6))
    await compact(session, 100_000)
    session.history += turns(6, 12)
    messages = await compact(session, 100_000)
    assert summary_texts(messages) == summary_texts(prompt(session)) == ["Summary 1", "Summary 2"]
    assert "Summary 1" not in summaries[1][1]["content"]


@pytest.mark.asyncio
async def test_a_folded_summary_passes_on_its_marker_for_untrusted_content(summaries):
    marker = {"trusted": False, "source": "compacted tool context", "tool_gate_untrusted": True}
    for metadata, marked in ((marker, True), ({}, False)):
        earlier = ChatMessage(role="system", content="[Conversation summary]\nFrom a web page",
                              metadata={"compacted": True, **metadata})
        session = chat(earlier, *turns(0, 6))
        messages = await compact(session, 8192)
        for summary in (messages[0], prompt(session)[0]):
            assert bool((summary.get("metadata") or {}).get("tool_gate_untrusted")) is marked


@pytest.mark.asyncio
async def test_a_deferred_plan_folds_only_the_summaries_it_read(summaries):
    earlier = ChatMessage(role="system", content="[Conversation summary]\nBefore", metadata={"compacted": True})
    session = chat(earlier, *turns(0, 6))
    plan = {}
    await compact(session, 8192, persist=False, compaction_state=plan)
    assert summary_texts(prompt(session)) == ["Before"]
    plan["planned_state"] = None
    session.history.insert(0, ChatMessage(role="system", content="[Conversation summary]\nUnseen"))
    assert compactor.apply_compaction_state(session, plan) is False
    del session.history[0]
    assert compactor.apply_compaction_state(session, plan) is True
    assert summary_texts(prompt(session)) == ["Summary 1"]


def test_a_chat_without_its_first_message_gets_a_note():
    system, answer, question = (
        {"role": role, "content": role} for role in ("system", "assistant", "user"))
    noted = compactor.start_with_user_message([system, answer, question])
    assert [m["role"] for m in noted] == ["system", "user", "assistant", "user"]
    for untouched in ([system, question, answer], [question], [system], []):
        assert compactor.start_with_user_message(untouched) is untouched
