import json
import pytest
from src.email_reply_stream import (
    reply_body,
    reply_or_plain_body,
    reply_word_count,
    stream_reply,
)


def test_analysis_is_not_a_reply():
    assert reply_body('The user wants me to draft a reply. Context Analysis: ...', complete=True) == ''
    assert reply_body('<think>analysis</think>', complete=True) == ''
    assert reply_body('<<<REPLY>>>Hi Jonathan', complete=True) == ''
    assert reply_body('<<<REPLY>>><think>analysis</think>Hi<<<END>>>', complete=True) == ''
    assert reply_body('analysis\n<<<REPLY>>>Hi Jonathan,\nThanks.<<<END>>>', complete=True) == 'Hi Jonathan,\nThanks.'


def test_plain_reply_is_accepted_when_markers_are_missing():
    body = 'Hi Jonathan,\n\nThanks for the update. I can send that tomorrow.\n\nBest,'
    assert reply_or_plain_body(body, complete=True) == body
    assert reply_or_plain_body('Thinking Process:\n1. Analyze the request...') == ''
    assert reply_or_plain_body('The user wants me to draft a reply.') == ''
    assert reply_or_plain_body('<<<REPLY>>>Hi without an end', complete=True) == ''


def test_reply_word_count_handles_japanese_without_spaces():
    japanese = 'お世話になっております。明日レポートをお送りします。よろしくお願いいたします。'
    assert reply_word_count(japanese) >= 4
    assert reply_word_count('Thanks.') < 4
    assert reply_word_count('Thank you very much') >= 4


@pytest.mark.asyncio
async def test_stream_accepts_plain_reply_without_markers(monkeypatch):
    from src import llm_core
    events = []
    async def model(*args, **kwargs):
        yield 'data: ' + json.dumps({'delta': 'Hi Jonathan,\n\nThanks.'}) + '\n\n'
    async def emit(event): events.append(event)
    monkeypatch.setattr(llm_core, 'stream_llm', model)
    raw, used = await stream_reply([('http://local', 'Ajax', {})], [], emit)
    assert used == 'Ajax'
    assert events[-1]['text'] == 'Hi Jonathan,\n\nThanks.'


@pytest.mark.asyncio
async def test_stream_rejects_visible_analysis(monkeypatch):
    from src import llm_core
    events = []
    async def model(*args, **kwargs):
        yield 'data: ' + json.dumps({'delta': 'Thinking Process:\n1. Analyze the request...'}) + '\n\n'
    async def emit(event): events.append(event)
    monkeypatch.setattr(llm_core, 'stream_llm', model)
    with pytest.raises(ValueError, match='analysis or an incomplete reply'):
        await stream_reply([('http://local', 'Ajax', {})], [], emit)
    assert events[-1]['text'] == ''


@pytest.mark.asyncio
async def test_stream_filters_reasoning_and_split_markers(monkeypatch):
    from src import llm_core
    calls, events = [], []
    async def model(*args, **kwargs):
        calls.append(kwargs)
        for delta in ['Private analysis.', '<<<REP', 'LY>>>Hi Jonathan,', '\nThanks.', '<<<EN', 'D>>>']:
            yield 'data: ' + json.dumps({'delta': delta}) + '\n\n'
    async def emit(event): events.append(event)
    monkeypatch.setattr(llm_core, 'stream_llm', model)
    raw, used = await stream_reply([('http://local', 'Ajax', {})], [], emit)
    assert used == 'Ajax'
    assert calls[0]['thinking_mode'] == 'off'
    assert events[-1]['text'] == 'Hi Jonathan,\nThanks.'
    assert all('analysis' not in e['text'] and '<<<' not in e['text'] for e in events)


@pytest.mark.asyncio
async def test_incomplete_stream_clears_partial_draft(monkeypatch):
    from src import llm_core
    events = []
    async def model(*args, **kwargs):
        yield 'data: ' + json.dumps({'delta': '<<<REPLY>>>Partial'}) + '\n\n'
    async def emit(event): events.append(event)
    monkeypatch.setattr(llm_core, 'stream_llm', model)
    with pytest.raises(ValueError, match='incomplete'):
        await stream_reply([('http://local', 'Ajax', {})], [], emit)
    assert events[-1]['text'] == ''
