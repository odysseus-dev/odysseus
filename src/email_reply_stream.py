"""Stream only the explicitly delimited email body, never model reasoning."""
import json
import re


_PLAIN_ANALYSIS_RE = re.compile(
    r'(?im)^\s*(?:#{1,6}\s*)?\**\s*'
    r'(?:thinking process|analysis|context analysis|reasoning|chain[- ]of[- ]thought)\b'
)
_PLAIN_REASONING_OPEN_RE = re.compile(
    r'(?i)^\s*(?:the user|the sender|we need|i need|let me|i should|we should|'
    r'okay,?\s*(?:let|i|we)|first,?\s*(?:i|we)\s+(?:need|should|will))\b'
)
_CJK_CHAR_RE = re.compile(r'[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]')


def reply_word_count(text):
    """Count whitespace words plus CJK characters as reply units."""
    text = (text or '').strip()
    if not text:
        return 0
    return len(text.split()) + len(_CJK_CHAR_RE.findall(text))


def reply_body(raw, *, complete=False):
    match = re.search(r'<<<\s*REPLY\s*>>>', raw, re.I)
    if not match:
        return ''
    body = raw[match.end():]
    end = re.search(r'<<<\s*END\s*>>>', body, re.I)
    if complete and not end:
        return ''
    body = body[:end.start()] if end else body.split('<', 1)[0]
    if re.search(r'</?think\b', body, re.I):
        return ''
    return body.strip()


def plain_reply_body(raw):
    """Accept a markerless reply only when it does not look like analysis."""
    body = (raw or '').strip()
    if not body or '<<<' in body or '>>>' in body:
        return ''
    if re.search(r'</?think\b', body, re.I):
        return ''
    sample = body[:600]
    if _PLAIN_ANALYSIS_RE.search(sample) or _PLAIN_REASONING_OPEN_RE.search(sample):
        return ''
    return body


def reply_or_plain_body(raw, *, complete=False):
    """Return a delimited reply when present, else a clean plain reply."""
    if re.search(r'<<<\s*REPLY\s*>>>', raw or '', re.I):
        return reply_body(raw, complete=complete)
    return plain_reply_body(raw)


async def stream_reply(candidates, messages, emit, *, max_tokens=1536):
    from src.llm_core import stream_llm
    error = 'No usable reply returned'
    for url, model, headers in candidates:
        raw = ''
        visible = ''
        await emit({'type': 'reply', 'text': ''})
        try:
            async for chunk in stream_llm(url, model, messages, headers=headers,
                    temperature=0.3, max_tokens=max_tokens, timeout=120, thinking_mode='off'):
                for line in chunk.splitlines():
                    if not line.startswith('data: ') or line[6:] == '[DONE]':
                        continue
                    event = json.loads(line[6:])
                    if event.get('error'):
                        raise RuntimeError(event['error'])
                    if event.get('thinking'):
                        continue
                    raw += event.get('delta') or ''
                    body = reply_body(raw)
                    if body != visible:
                        visible = body
                        await emit({'type': 'reply', 'text': body})
            final = reply_or_plain_body(raw, complete=True)
            if not final:
                raise ValueError('Model returned analysis or an incomplete reply, not a finished email')
            if final != visible:
                visible = final
                await emit({'type': 'reply', 'text': final})
            return raw, model
        except Exception as exc:
            error = str(exc)
            await emit({'type': 'reply', 'text': ''})
    raise ValueError(error)
