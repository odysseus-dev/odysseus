"""Readable, bounded browser evidence without duplicate reference dictionaries."""
import json
import re


# Layout without a name or a ref says nothing and pushed the content out of the budget.
_LAYOUT = re.compile(
    r'- ?(?:generic|list|listitem|paragraph|banner|main|navigation|complementary|contentinfo|group|section|article|'
    r'figure|strong|emphasis|superscript|subscript|image|separator|LineBreak|LayoutTable\w*|row|rowgroup)'
    r'(?: \[level=\d+\])?:?')
SHORTENED = 'Page observation shortened at line boundaries.'


def _readable_lines(snapshot):
    lines = []
    for line in snapshot.splitlines():
        text = ' '.join(line.split())
        if _LAYOUT.fullmatch(text) or re.fullmatch(r'(?:- ?)?generic(?: \[ref=e\d+\])?:?', text):
            continue
        if text.startswith('- StaticText "'):
            text = '- ' + text[len('- StaticText '):]
            # Empty text and icon-font characters.
            if not re.sub(r'[\s"\ue000-\uf8ff]', '', text[2:]):
                continue
            # A link is followed by its own text once more.
            if lines and not lines[-1].lstrip().startswith('- "') and text[2:] in lines[-1]:
                continue
        indent = (len(line) - len(line.lstrip())) // 4 if line[:1] == ' ' else 0
        lines.append(' ' * min(indent, 4) + text if text.startswith('- ') else line)
    return lines


def compact_browser_observation(value, budget=8000):
    notices, pages = [], []

    def visit(item):
        if isinstance(item, list):
            for child in item:
                visit(child)
        elif isinstance(item, dict):
            if item.get('error'):
                notices.append('Error: ' + str(item['error'])[:1000])
            if item.get('exit_code') not in (None, 0):
                notices.append('Exit code: ' + str(item['exit_code']))
            if item.get('success') is False:
                notices.append('Browser command failed.')
            snapshot = item.get('snapshot') or item.get('text')
            if item.get('title'):
                notices.append('Title: ' + str(item['title']))
            url = item.get('url') or item.get('origin')
            if isinstance(snapshot, str) and snapshot.strip():
                # Snapshot text already contains labels and refs in DOM order.
                # The refs mapping repeats them and buries menus in raw JSON.
                lines = _readable_lines(snapshot)
                pages.append(('URL: ' + str(url) + '\n' if url else '') + '\n'.join(lines))
            elif url:
                notices.append('URL: ' + str(url))
            for key in ('result', 'output'):
                if key in item:
                    visit(item[key])
        elif isinstance(item, str):
            try:
                parsed = json.loads(item)
            except (ValueError, TypeError):
                # CLI status text precedes the JSON post-interaction state.
                # Labels are one line; stopping at \n keeps the split linear.
                parts = re.split(r'\n\n\[(?:post-[^\]\n]+|page state after failed [^\]\n]+)\]\n', item)
                if len(parts) > 1:
                    for part in parts:
                        visit(part)
                elif item.strip():
                    notices.append(item.strip())
            else:
                if isinstance(parsed, (dict, list)):
                    visit(parsed)
                else:
                    notices.append(str(parsed))

    visit(value)
    if not notices and not pages:
        notices.append(json.dumps(value, ensure_ascii=False))
    prefix = '\n'.join(dict.fromkeys(notices))[:2000]
    body = pages[-1] if pages else ''
    if not pages:
        prefix = '\n'.join(dict.fromkeys(notices))
    text = (prefix + '\n\n' + body).strip()
    if len(text) <= budget:
        return text
    hint = f'\n[{SHORTENED} Use a focused snapshot/read to inspect omitted content; do not guess refs.]\n'
    room = budget - len(hint)
    head = text[:room * 2 // 3].rsplit('\n', 1)[0]
    tail = text[-room // 3:].split('\n', 1)[-1]
    return head + hint + tail
