"""Compact transport recovery proposals at distinct result-processing phases.

URL histories, suppression rounds, evidence accounting and streamed events belong
to the coordinator. Proposals do not admit calls or perform retrieval.
"""
from __future__ import annotations
import json
import re


def browser_observation_page_missing(raw):
    """Recognize a rendered error page, rather than an article mentioning 404."""
    text = str(raw or '')
    return bool(re.search(
        r"(?:heading[^\n]{0,120}(?:Whoops!|Page not found|404)|"
        r"This page doesn[’']t exist or can[’']t be found\.)",
        text, re.I,
    ))


def browser_observation_access_blocked(raw):
    """Identify browser observations containing only an access gate."""
    try:
        decoded = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        decoded = None
    rows = decoded if isinstance(decoded, list) else [decoded]
    page_title = ''
    for row in rows:
        if not isinstance(row, dict):
            continue
        payload = row.get('result') if isinstance(row.get('result'), dict) else row
        # A new navigation supersedes the previous page title in a batch.
        if 'title' in payload:
            page_title = str(payload['title']).strip().casefold().rstrip('.!')
        if (page_title in {'client challenge', 'just a moment', 'security verification', 'verify you are human'}
                and str(payload.get('snapshot', '')).strip() == '(empty page)'):
            return True
    return bool(re.search(
        r"\b(?:captcha|access\s+(?:is\s+)?temporarily\s+restricted|access\s+denied|"
        r"verify\s+(?:that\s+)?you(?:\s+are|'re)\s+human|checking\s+your\s+browser|"
        r"unusual\s+(?:activity|traffic))\b",
        str(raw or ''),
        re.I,
    ))


def web_fetch_observation_is_boilerplate(raw):
    """Detect a nominally successful fetch containing repeated site chrome only."""
    text = re.sub(r'\s+', ' ', str(raw or '')).strip()
    words = re.findall(r"[A-Za-z0-9][A-Za-z0-9'’-]*", text.casefold())
    if len(words) < 100:
        return False
    width = 12
    shingles = [tuple(words[index:index + width]) for index in range(len(words) - width + 1)]
    if not shingles:
        return False
    counts = {}
    for shingle in shingles:
        counts[shingle] = counts.get(shingle, 0) + 1
    repeated = sum(count - 1 for count in counts.values() if count > 1)
    return max(counts.values(), default=0) >= 3 and repeated / len(shingles) >= 0.25


def browser_transport_recovery(args, output, available_tools, failed_fetch_urls, *, open_url):
    """Recover failed navigation without replaying possibly mutating actions."""
    url = open_url(args)
    if not url.startswith(('https://', 'http://')):
        return ''
    if not re.search(
        r'net::ERR_(?:HTTP2_PROTOCOL_ERROR|QUIC_PROTOCOL_ERROR|CONNECTION_RESET|'
        r'CONNECTION_CLOSED|CONNECTION_TIMED_OUT|TIMED_OUT|NAME_NOT_RESOLVED)\b',
        str(output),
    ):
        return ''
    if args.get('action') == 'batch':
        commands = args.get('commands') or args.get('steps') or []
        for command in commands:
            action = (command.get('action') or command.get('command')) if isinstance(command, dict) else (
                command[0] if isinstance(command, list) and command else None
            )
            if action == 'find' and isinstance(command, list) and (
                len(command) == 2 or (len(command) == 4 and command[-1] == 'text')
            ):
                continue
            if action not in {'open', 'snapshot', 'read'}:
                return ''
    prefix = (
        'Browser navigation failed; this is not page evidence and does not complete '
        'the user task. Preserve the original objective and latest corrected URL/domain '
        'from the conversation. Do not ask permission for another permitted read-only '
        'retrieval. Do not repeat this browser navigation or use shell/network workarounds. '
    )
    if 'web_fetch' in available_tools and url.rstrip('/') not in failed_fetch_urls:
        return prefix + 'Use web_fetch once for this exact URL: ' + url
    if 'web_search' in available_tools:
        return prefix + (
            'Use web_search scoped to the requested site and original objective to find '
            'relevant exact pages. Do not invent URL paths or treat homepage boilerplate '
            'as sufficient evidence. If no usable evidence is available, explain the limitation.'
        )
    return prefix + 'No permitted retrieval fallback remains; explain the access limitation honestly.'


def expand_concatenated_write_calls(calls, *, max_calls=16,
    canonical,
    json,
    strip_tool_blocks,
):
    """Split one unambiguous stream of write_file JSON objects.

    Some OpenAI-compatible providers serialize a requested multi-call batch as
    adjacent JSON objects inside one ``arguments`` string.  Recover only the
    narrow write-file shape; all expanded calls still pass the ordinary schema,
    policy, workspace, repeat, and execution checks later in the loop.
    """
    expanded = []
    recovered_count = 0
    decoder = json.JSONDecoder()
    for call in calls or ():
        function = call.get('function') or {}
        raw = function.get('arguments') or ''
        if canonical(function.get('name', '')) != 'write_file':
            expanded.append(call)
            continue
        try:
            json.loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError):
            pass
        else:
            expanded.append(call)
            continue
        if not isinstance(raw, str):
            expanded.append(call)
            continue
        items = []
        cursor = 0
        try:
            while cursor < len(raw):
                while cursor < len(raw) and raw[cursor].isspace():
                    cursor += 1
                if cursor >= len(raw):
                    break
                item, cursor = decoder.raw_decode(raw, cursor)
                items.append(item)
                if len(items) > max_calls:
                    raise ValueError('too many concatenated write calls')
        except (TypeError, ValueError, json.JSONDecodeError):
            # Qwen's native parser can leave one complete, grounded writer
            # object followed by textual <tool_call> blocks in the same
            # argument.  Execute only that leading writer.  The trailing calls
            # may depend on reads that have not run yet, so they stay inert and
            # the next model round can propose them normally with fresh
            # evidence.
            try:
                leading, end = decoder.raw_decode(raw)
            except (TypeError, ValueError, json.JSONDecodeError):
                leading, end = None, 0
            tail = raw[end:].strip() if end else ''
            markup_openers = tail.count('<tool_call>')
            markup_closers = tail.count('</tool_call>')
            bounded_markup = (
                tail.startswith('<tool_call>')
                and 1 <= markup_openers <= 32
                # A provider may truncate the last textual call at its output
                # limit.  It remains inert; only the complete leading JSON
                # writer is recovered.
                and markup_closers in {markup_openers, markup_openers - 1}
                and not strip_tool_blocks(
                    tail,
                    skip_fenced=True,
                    additional_tool_names=('bash', 'python', 'read_file', 'write_file'),
                ).strip()
            )
            if (
                bounded_markup
                and isinstance(leading, dict)
                and set(leading) == {'path', 'content'}
                and isinstance(leading['path'], str)
                and bool(leading['path'].strip())
                and isinstance(leading['content'], str)
            ):
                base_id = str(call.get('id') or 'call_write')
                expanded.append({
                    'id': f'{base_id}_0',
                    'type': 'function',
                    'function': {
                        'name': function.get('name', 'write_file'),
                        'arguments': json.dumps(leading, ensure_ascii=False),
                    },
                })
                recovered_count += 1
                continue
            expanded.append(call)
            continue
        if not (2 <= len(items) <= max_calls) or not all(
            isinstance(item, dict)
            and set(item) == {'path', 'content'}
            and isinstance(item['path'], str)
            and bool(item['path'].strip())
            and isinstance(item['content'], str)
            for item in items
        ):
            expanded.append(call)
            continue
        base_id = str(call.get('id') or 'call_write')
        for index, item in enumerate(items):
            expanded.append({
                'id': f'{base_id}_{index}',
                'type': 'function',
                'function': {
                    'name': function.get('name', 'write_file'),
                    'arguments': json.dumps(item, ensure_ascii=False),
                },
            })
        recovered_count += len(items)
    return expanded, recovered_count
