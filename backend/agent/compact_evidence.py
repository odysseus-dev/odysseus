"""Phase-local projections for compact web evidence accounting."""
import re


def _web_source_rows(text):
    """Extract numbered source title/URL rows with monotonic line scans."""
    rows = []
    position = 0
    length = len(text)
    while position < length:
        if position and text[position - 1] != "\n":
            newline = text.find("\n", position)
            if newline < 0:
                break
            position = newline + 1
            continue
        cursor = position
        if cursor >= length or text[cursor] != "[":
            newline = text.find("\n", cursor)
            if newline < 0:
                break
            position = newline + 1
            continue
        cursor += 1
        digit_start = cursor
        while cursor < length and text[cursor].isdigit():
            cursor += 1
        if cursor == digit_start or cursor >= length or text[cursor] != "]":
            position += 1
            continue
        cursor += 1
        if cursor >= length or not text[cursor].isspace():
            position += 1
            continue
        while cursor < length and text[cursor].isspace():
            cursor += 1
        title_start = cursor
        title_line_end = text.find("\n", title_start)
        if title_line_end < 0:
            break
        title_end = title_line_end
        while title_end > title_start and text[title_end - 1].isspace():
            title_end -= 1
        url_start = title_line_end + 1
        while url_start < length and text[url_start].isspace():
            url_start += 1
        scheme_length = 7 if text.startswith("http://", url_start) else 8 if text.startswith("https://", url_start) else 0
        if title_end > title_start and scheme_length:
            url_end = url_start + scheme_length
            while url_end < length and not text[url_end].isspace():
                url_end += 1
            rows.append((text[title_start:title_end], text[url_start:url_end]))
            position = url_end
            continue
        newline = text.find("\n", position)
        if newline < 0:
            break
        position = newline + 1
    return rows


def web_source_links(raw, *, max_items=1, prefer_official=False, query=''):
    """Extract stable title/URL pairs from the web tool's source preamble."""
    text = str(raw or '')
    rows = _web_source_rows(text)
    query_tokens = set(re.findall(r'[a-z0-9]+', str(query or '').casefold())) - {
        'the', 'a', 'an', 'official', 'source', 'link', 'page', 'website',
        'site', 'guide', 'search', 'find', 'for', 'return',
    }
    if query_tokens:
        scored = []
        for position, row in enumerate(rows):
            source_tokens = set(re.findall(r'[a-z0-9]+', (row[0] + ' ' + row[1]).casefold()))
            overlap = len(query_tokens & source_tokens)
            if overlap:
                scored.append((-overlap, position, row))
        rows = [row for _, _, row in sorted(scored)]
    if prefer_official:
        secondary_hosts = {
            'wikipedia.org', 'reddit.com', 'medium.com', 'youtube.com',
            'facebook.com', 'linkedin.com', 'x.com', 'twitter.com',
            'manuals.plus', 'manualslib.com',
        }
        primary = []
        official_domains = official_domains_for_text(query)
        from urllib.parse import urlparse
        for row in rows:
            host = (urlparse(row[1]).hostname or '').removeprefix('www.').casefold()
            if any(host == item or host.endswith('.' + item) for item in secondary_hosts):
                continue
            query_host_match = any(
                host == domain or host.endswith('.' + domain)
                for domain in official_domains
            )
            if query_host_match:
                primary.append(row)
        rows = primary
    links = []
    for title, url in rows[:max_items]:
        clean_url = url.rstrip('.,;)]')
        clean_title = title.strip().replace('[', '\\[').replace(']', '\\]')
        links.append((clean_url, f'[Source: {clean_title}]({clean_url})'))
    return links


def official_domains_for_text(text):
    """Return conservative first-party domains for recognizable entities."""
    value = str(text or '').casefold()
    mappings = (
        (r'\b(?:gpt(?:-?\d(?:\.\d)?)?|openai|chatgpt)\b', ('openai.com',)),
        (r'\b(?:python\s+packaging|pypa)\b', ('packaging.python.org', 'pypa.io')),
        (r'\bpython\b', ('python.org',)),
        (r'\brust\b', ('rust-lang.org',)),
        (r'\bnode(?:\.js|js)?\b', ('nodejs.org',)),
        (r'\b(?:hugging\s*face|transformers)\b', ('huggingface.co',)),
        (r'\bqwen\b', ('qwen.ai', 'huggingface.co')),
    )
    domains = []
    for pattern, values in mappings:
        if re.search(pattern, value, re.I):
            domains.extend(values)
    return tuple(dict.fromkeys(domains))
