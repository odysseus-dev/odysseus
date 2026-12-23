"""Compact-engine terminal response and list projection helpers."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Callable

from src.tool_utils import clip_middle
from src.turn_contract import note_read_intent
from backend.agent.compact_editor import editor_batch_continues
from backend.agent.compact_tool_surface import canonical


@dataclass(frozen=True)
class CompactResultProjection:
    response: str
    needs_tool_free_synthesis: bool = False


@dataclass(frozen=True)
class CompactResultDependencies:
    canonical: Callable[..., str]
    documents: Callable[..., str]
    shell_listing: Callable[..., str]
    direct_shell_request: Callable[..., bool]
    shell_output: Callable[..., str]
    ui_panel: Callable[..., str]
    memory: Callable[..., str]
    tasks: Callable[..., str]
    task_list_requires_synthesis: Callable[..., bool]
    skills: Callable[..., str]
    cookbook_servers: Callable[..., str]
    item_limit: Callable[..., int]


def project_compact_result(*, tool_type, args, result, output, failed,
                           proposal_count, latest_user, turn_contract,
                           required_artifacts, successful_artifact_write,
                           previous_response, dependencies):
    """Select the compact renderer for one completed tool result."""
    response = previous_response
    needs_synthesis = False
    if (
        proposal_count == 1
        and tool_type is not None
        and tool_type == 'manage_documents'
        and str(args.get('action') or '').replace('-', '_').casefold() == 'list'
        and not failed
    ):
        response = dependencies.documents(
            result, user_text=latest_user,
            max_items=dependencies.item_limit(turn_contract, 8),
        )
    if (
        proposal_count == 1
        and tool_type is not None
        and dependencies.canonical(tool_type) == 'bash'
        and not failed
    ):
        shell_terminal_response = dependencies.shell_listing(
            output, user_text=latest_user,
        )
        if not shell_terminal_response and dependencies.direct_shell_request(latest_user):
            shell_terminal_response = dependencies.shell_output(output)
        artifact_pending = bool(
            required_artifacts and not successful_artifact_write
        )
        if shell_terminal_response and not artifact_pending:
            response = shell_terminal_response
        elif not artifact_pending:
            # Successful mutating shell commands commonly have
            # no stdout.  The executor's ``(no output)`` sentinel
            # is evidence, not a useful user-facing answer.  Give
            # the model one tool-free round to confirm precisely
            # what the completed command did without risking a
            # duplicate execution.
            needs_synthesis = True
    if (
        proposal_count == 1
        and tool_type is not None
        and dependencies.canonical(tool_type) == 'ui_control'
        and not failed
    ):
        response = dependencies.ui_panel(
            result, args=args,
        ) or response
    if (
        proposal_count == 1
        and tool_type is not None
        and tool_type == 'manage_memory'
        and str(args.get('action') or '').replace('-', '_').casefold() == 'list'
        and not failed
    ):
        response = dependencies.memory(
            output, user_text=latest_user,
            max_items=dependencies.item_limit(turn_contract, 20),
        )
    if (
        proposal_count == 1
        and tool_type is not None
        and tool_type == 'manage_tasks'
        and str(args.get('action') or '').replace('-', '_').casefold() == 'list'
        and not failed
    ):
        response = dependencies.tasks(
            output, user_text=latest_user,
            max_items=dependencies.item_limit(turn_contract, 20),
        )
        if dependencies.task_list_requires_synthesis(latest_user):
            # The dependencies.canonical list renderer cannot answer a
            # comparison or question about schedule fields.
            # Give the model one no-tools synthesis round over
            # the successful task evidence instead of replacing
            # the requested answer with a generic inventory.
            response = ''
            needs_synthesis = True
    if (
        proposal_count == 1
        and tool_type is not None
        and tool_type == 'manage_skills'
        and str(args.get('action') or '').replace('-', '_').casefold()
        in {'list', 'index', 'search', 'find'}
        and not failed
    ):
        response = dependencies.skills(
            output, user_text=latest_user,
            max_items=dependencies.item_limit(turn_contract, 20),
        )
    if (
        proposal_count == 1
        and tool_type is not None
        and tool_type == 'list_cookbook_servers'
        and not failed
    ):
        response = dependencies.cookbook_servers(
            output, user_text=latest_user,
        )
    if (
        proposal_count == 1
        and tool_type is not None
        and dependencies.canonical(tool_type) == 'list_emails'
        and result.get('email_backend_unavailable') is True
    ):
        response = (
            "I couldn't check the inbox because one or more email accounts are "
            "currently unavailable. No reliable empty-inbox result was returned."
        )
    return CompactResultProjection(response, needs_synthesis)


def requested_item_limit(user_text, *, default, maximum=50):
    """Resolve an explicit user-facing result cap for canonical renderers."""
    text = str(user_text or '')
    number_words = {
        'one': 1, 'two': 2, 'three': 3, 'four': 4, 'five': 5,
        'six': 6, 'seven': 7, 'eight': 8, 'nine': 9, 'ten': 10,
    }
    count = r'(\d+|one|two|three|four|five|six|seven|eight|nine|ten)'
    match = re.search(
        r'\b(?:at\s+most|up\s+to|no\s+more\s+than|'
        r'cap(?:\s+(?:it|them|the\s+(?:answer|list)))?\s+at|'
        r'max(?:imum)?(?:\s+of)?|(?:i\s+)?only(?:\s+(?:need|want|show))?'
        r'(?:\s+(?:the\s+)?first)?|need\s+only|just(?:\s+(?:the\s+)?first)?|'
        r'limit(?:ed)?\s+to|trim(?:\s+it|\s+them|\s+the\s+list)?\s+to|return|show|list)\s+' + count + r'\b',
        text, re.IGNORECASE,
    )
    if not match:
        match = re.search(
            r'\b' + count + r'\s+(?:short\s+)?(?:titles?|items?|results?|entries?|names?|things?)?'
            r'(?:\s*(?:and|\+|with)\s+(?:their\s+)?(?:status(?:es)?|states?|times?))?\s*'
            r'(?:at\s+most|max(?:imum)?|only|tops?)\b'
            r'(?:\s*,\s*(?:no\s+edits?|read[- ]only))?',
            text, re.IGNORECASE,
        )
    if not match:
        match = re.search(
            r'\b(?:titles?|items?|results?|entries?|names?|ones?|things?)\s*[,;:-]?\s*'
            + count + r'\s*(?:at\s+most|max(?:imum)?|only|tops?)\b',
            text, re.IGNORECASE,
        )
    if not match:
        match = re.search(
            r'\b' + count + r'\s+short\s+(?:ones?|items?|entries?|bits?)\b',
            text, re.IGNORECASE,
        )
    if not match:
        match = re.search(
            r'\b' + count + r'\s+is\s+(?:fine|enough|plenty)\b',
            text, re.IGNORECASE,
        )
    if not match:
        match = re.search(
            r'\b(?:first|same)\s+' + count
            + r'(?:\s+(?:short\s+)?(?:titles?|items?|results?|entries?|names?|ones?|bits?))?\b',
            text, re.IGNORECASE,
        )
    if not match:
        match = re.search(
            r'\b(?:like\s+)?' + count + r'\s+(?:titles?|items?|results?|entries?|names?|ones?|bits?|things?)'
            r'(?:\s*(?:and|\+)\s+(?:their\s+)?(?:status(?:es)?|states?))?'
            r'(?:\s*(?:\+|and)\s+(?:whether|if)\b[^.!?]*)?[.!?]*\s*$',
            text, re.IGNORECASE,
        )
    if not match and re.search(r'\b(?:(?:only|just)\s+a|first|top)\s+(?:few|couple)\b', text, re.I):
        return min(maximum, 3)
    if not match and re.search(r'\b(?:just\s+)?(?:list|show)(?:\s+me)?\s+a\s+few\b', text, re.I):
        return min(maximum, 3)
    if not match:
        match = re.search(
            r'\b(?:keep\s+it\s+to|(?:maybe\s+)?(?:first|top)|(?:the\s+)?next|same)\s+'
            + count + r'\b', text, re.I,
        )
    if not match:
        match = re.search(r'[,;]\s*' + count + r'[.!?]*\s*$', text, re.I)
    if not match:
        return default
    token = match.group(1).casefold()
    value = int(token) if token.isdigit() else number_words[token]
    return max(0, min(maximum, value))

def _bounded_structured_list(summary, *, user_text):
    """Keep capped list history identical to the rows visible to the user."""
    if requested_item_limit(user_text, default=None) is None:
        return summary
    return str(summary or '').split('<!-- ody-more-', 1)[0].rstrip()

def _partial_json_string_field(raw, field):
    """Recover one JSON string when transport clipping removed its closing envelope."""
    if not isinstance(raw, str):
        return ''
    marker = re.search(r'"' + re.escape(field) + r'"\s*:\s*"', raw)
    if not marker:
        return ''
    start = marker.end()
    escaped = False
    end = len(raw)
    for index in range(start, len(raw)):
        char = raw[index]
        if escaped:
            escaped = False
        elif char == '\\':
            escaped = True
        elif char == '"':
            end = index
            break
    fragment = raw[start:end]
    # A clip may land inside an escape sequence. Trim only the incomplete
    # tail; never interpret the rest as Python or shell syntax.
    for trim in range(0, min(7, len(fragment)) + 1):
        candidate = fragment[:len(fragment) - trim] if trim else fragment
        try:
            value = json.loads('"' + candidate + '"')
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        return value if isinstance(value, str) else ''
    return ''

_PAGE_LISTING_WORDS = ("stories", "articles", "posts", "headlines", "pages")

def _listing_allowed(char):
    return char == " " or char in ".:/-" or char == "_" or char.isalnum()

def _allowed_then_space(value):
    """Whether value can be class+ followed by whitespace+, without retries."""
    if len(value) < 2:
        return False
    first_disallowed = next((i for i, char in enumerate(value) if not _listing_allowed(char)), len(value))
    if first_disallowed < len(value):
        return first_disallowed > 0 and all(char.isspace() for char in value[first_disallowed:])
    return value[-1].isspace()

def _space_then_allowed(value):
    """Whether value can be whitespace+ followed by the listing class+."""
    if len(value) < 2:
        return False
    first_nonspace = next((i for i, char in enumerate(value) if not char.isspace()), len(value))
    if first_nonspace < len(value):
        return first_nonspace > 0 and all(_listing_allowed(char) for char in value[first_nonspace:])
    trailing_spaces = len(value) - len(value.rstrip(" "))
    return trailing_spaces > 0 and (len(value) > trailing_spaces or trailing_spaces >= 2)

def _page_listing_request(user_text):
    value = str(user_text or '').lstrip()
    nonspace_end = len(value.rstrip())
    if value[nonspace_end - 1:nonspace_end] in ("!", "?"):
        value = value[:nonspace_end - 1]
    lead = re.match(
        r"(?:top|latest|recent|list(?: the)?|show(?: me)?(?: the)?)(?=\s)",
        value, re.I,
    )
    if not lead:
        return False
    cursor = lead.end()
    while cursor < len(value) and value[cursor].isspace():
        cursor += 1
    body = value[cursor:]
    nonspace_end = len(body.rstrip())
    terminal_end = nonspace_end
    if body[terminal_end - 1:terminal_end] == ".":
        terminal_end = len(body[:terminal_end - 1].rstrip())
    first_disallowed = len(body)
    last_disallowed = -1
    first_nonspace_after_disallowed = len(body)
    for index, char in enumerate(body):
        if not _listing_allowed(char):
            first_disallowed = min(first_disallowed, index)
            if index < nonspace_end:
                last_disallowed = index
        if index >= first_disallowed and not char.isspace():
            first_nonspace_after_disallowed = min(first_nonspace_after_disallowed, index)
    last_literal_space = body.rfind(" ")
    for word in _PAGE_LISTING_WORDS:
        for candidate in re.finditer(word, body, re.I):
            start = candidate.start()
            prefix_allowed = start >= 2 and (
                body[start - 1].isspace() if start <= first_disallowed
                else first_disallowed > 0 and start <= first_nonspace_after_disallowed
            )
            if start == 0 or prefix_allowed:
                after_start = candidate.end()
                if after_start >= terminal_end:
                    return True
                on = after_start
                while on < len(body) and body[on].isspace():
                    on += 1
                if on > after_start and body[on:on + 2].casefold() == "on":
                    tail_start = on + 2
                    tail_end = tail_start
                    while tail_end < len(body) and body[tail_end].isspace():
                        tail_end += 1
                    if len(body) - tail_start >= 2 and tail_end > tail_start:
                        if tail_end < len(body):
                            if last_disallowed < tail_end:
                                return True
                        elif last_literal_space > tail_start:
                            return True
    return False

def page_listing_response(entries, user_text, max_items=10):
    """Render simple page listings from observed titles/URLs, never synthesized rankings."""
    if not _page_listing_request(user_text) or re.search(r'\b(?:and|compare|summarize|analyse|analyze|about|by|since|yesterday)\b', user_text, re.I):
        return ''
    from urllib.parse import quote, urlsplit
    from html import escape
    rows = []
    for entry in entries[:max_items]:
        title, url = str(entry.get('title') or ''), str(entry.get('url') or '')
        try:
            parsed = urlsplit(url)
            if parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username or parsed.password:
                continue
        except ValueError:
            continue
        title = re.sub(r'([\\\[\]*_`])', r'\\\1', escape(' '.join(title.split()), quote=False))
        if title:
            target = quote(url, safe=":/?#[]@!$&'()*+,;=%~_-.")
            rows.append(f'{len(rows) + 1}. [{title}](<{target}>)')
    return ('In page order:\n\n' + '\n'.join(rows)) if rows else ''

def calendar_terminal_response(raw, *, user_text='', max_items=8):
    """Render linked calendar evidence compactly without another LLM pass."""
    from src.tool_result_summaries import _calendar_list_summary_from_tool_output

    payload = raw
    try:
        decoded = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError, json.JSONDecodeError):
        decoded = None
    if isinstance(decoded, dict):
        payload = decoded.get('response') or decoded.get('results') or decoded.get('output') or raw
    elif isinstance(raw, str) and raw.lstrip().startswith('{'):
        payload = _partial_json_string_field(raw, 'response') or raw
    summary = _calendar_list_summary_from_tool_output(
        payload,
        max_items=requested_item_limit(user_text, default=max_items),
        include_details=False,
        user_text=user_text,
    ) or str(raw or '').removeprefix('AI: ').strip()
    return _bounded_structured_list(summary, user_text=user_text)

def notes_terminal_response(raw, *, user_text='', max_items=20):
    """Render linked note locator evidence without a lossy model paraphrase."""
    from src.tool_result_summaries import _note_list_summary_from_tool_output

    summary = _note_list_summary_from_tool_output(
        raw, max_items=requested_item_limit(user_text, default=max_items),
    )
    return _bounded_structured_list(summary, user_text=user_text)

def note_locator_followup(raw, *, user_text=''):
    """Require a body read before answering a note-content request."""
    _, needs_body = note_read_intent(user_text)
    if not needs_body or note_search_result_empty(raw):
        return ''
    listing = notes_terminal_response(raw, user_text=user_text, max_items=5)
    match = re.search(r'\(#note-([A-Za-z0-9_-]+)\)', listing)
    if not match:
        return ''
    return (
        'The notes result contains titles only, not the body. '
        f'Call manage_notes with action="view" and id="{match.group(1)}" now. '
        'Use the returned body to answer the request; do not infer content from the title.'
    )

def documents_terminal_response(raw, *, user_text='', max_items=8):
    """Render linked document rows under the user's explicit global cap."""
    from src.tool_result_summaries import _document_list_summary_from_tool_output

    payload = raw
    try:
        decoded = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError, json.JSONDecodeError):
        decoded = None
    if isinstance(decoded, dict):
        payload = decoded.get('response') or decoded.get('results') or decoded.get('output') or raw
    return _document_list_summary_from_tool_output(
        str(payload or ''),
        max_items=requested_item_limit(user_text, default=max_items),
    )

def shell_listing_terminal_response(raw, *, user_text=''):
    """Return successful read-only listing evidence when prose omits the rows."""
    # Bare words such as "list every move" or "list the findings" describe
    # the shape of the eventual answer; they do not ask for shell stdout. The
    # old broad matcher made an intermediate ``ls`` (for example, after video
    # frame extraction) terminate the whole agent turn as "Workspace items".
    # Only let the shell own rendering when the user explicitly requested a
    # filesystem/directory listing.
    if not re.search(
        r'\b(?:list|show|display|name)\b[^\n]{0,48}'
        r'\b(?:files?|folders?|director(?:y|ies)|workspace items?|paths?|filenames?)\b'
        r'|\b(?:files?|folders?|director(?:y|ies)|workspace items?|paths?|filenames?)\b'
        r'[^\n]{0,48}\b(?:list|names?)\b'
        r'|\blist\b[^\n]{0,32}\b(?:whats|what\'s|what is)\s+in\s+there\b',
        str(user_text or ''),
        re.I,
    ):
        return ''
    payload = raw
    try:
        decoded = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError, json.JSONDecodeError):
        decoded = None
    if isinstance(decoded, dict):
        payload = decoded.get('output') or decoded.get('stdout') or decoded.get('results') or ''
    rows = [line.strip() for line in str(payload or '').splitlines() if line.strip()]
    if not rows:
        return ''
    limit = requested_item_limit(user_text, default=50, maximum=100)
    shown = [f'- {line}' for line in rows[:limit]]
    if len(rows) > len(shown):
        shown.append(f'- ...and {len(rows) - len(shown)} more items.')
    return f'Workspace items ({len(rows)}):\n' + '\n'.join(shown)

def shell_output_terminal_response(raw, *, maximum=4000):
    """Return bounded stdout from one successful shell call."""
    payload = raw
    try:
        decoded = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError, json.JSONDecodeError):
        decoded = None
    if isinstance(decoded, dict):
        payload = decoded.get('output') or decoded.get('stdout') or ''
    text = str(payload or '').strip()
    if not text or text.casefold() in {'(no output)', 'no output'}:
        return ''
    return text[:maximum] + ('\n…' if len(text) > maximum else '')

def direct_shell_output_request(user_text):
    """Whether raw stdout itself is the deliverable requested by the user."""
    text = str(user_text or '')
    return bool(re.search(
        r'\b(?:run|execute)\b[^\n]{0,32}\b(?:this\s+)?(?:command|script)\b'
        r'|\b(?:bash|shell|terminal|stdout|command output)\b'
        r'|\b(?:print|show|tell me|what(?:\'s| is))\b[^\n]{0,40}'
        r'\b(?:hostname|working directory|current directory|workspace path|pwd)\b',
        text,
        re.I,
    ))

def ui_panel_terminal_response(raw, *, args=None):
    """Render only UI state confirmed by a successful ui_control result."""
    command = dict(args or {})
    action = str(command.get('action') or '').casefold()
    result = raw if isinstance(raw, dict) else {}
    confirmed = str(result.get('ui_event') or '').casefold()
    if action == 'open_panel' and confirmed == 'open_panel':
        panel = str(result.get('panel') or command.get('name') or command.get('panel') or '').strip().casefold()
        view_label = str(result.get('view_label') or '').strip().casefold()
        if panel and view_label:
            return f'{panel.replace("_", " ").title()} {view_label.replace("_", " ")} view is open.'
        return f'{panel.replace("_", " ").title()} panel is open.' if panel else ''
    if action == 'set_theme' and confirmed == 'set_theme':
        theme = str(result.get('theme_name') or command.get('name') or command.get('value') or '').strip()
        return f'{theme.replace("_", " ").title()} theme is active.' if theme else ''
    if action == 'create_theme' and confirmed == 'create_theme':
        theme = str(result.get('theme_name') or command.get('name') or command.get('value') or '').strip()
        return f'{theme.replace("_", " ").title()} theme was created and applied.' if theme else ''
    if action == 'get_theme' and result.get('theme_known') is True:
        theme = str(result.get('current_theme') or '').strip()
        return f'Current theme: {theme}.' if theme else ''
    if action == 'get_toggles' and result.get('toggle_states_known') is True:
        states = result.get('toggle_states') or {}
        rows = [
            f'- {name.replace("_", " ")}: {"on" if enabled else "off"}'
            for name, enabled in states.items() if isinstance(enabled, bool)
        ]
        return 'Current toggles:\n' + '\n'.join(rows) if rows else ''
    return ''

def ui_toggle_state_result(client_runtime_context):
    """Return request-resolved WebUI toggle state as model evidence."""
    context = client_runtime_context if isinstance(client_runtime_context, dict) else {}
    raw = context.get('web_ui_state')
    if not isinstance(raw, dict):
        return {
            'results': 'Current client toggle state is unavailable.',
            'toggle_states_known': False,
        }
    names = ('web', 'bash', 'rag', 'research', 'incognito', 'document_editor')
    states = {name: raw[name] for name in names if isinstance(raw.get(name), bool)}
    if not states:
        return {
            'results': 'Current client toggle state is unavailable.',
            'toggle_states_known': False,
        }
    return {
        'results': '\n'.join(
            f'{name}: {"on" if enabled else "off"}' for name, enabled in states.items()
        ),
        'toggle_states': states,
        'toggle_states_known': True,
    }

def memory_terminal_response(raw, *, user_text='', max_items=20):
    """Render a bounded linked memory listing from successful evidence."""
    from src.tool_result_summaries import _memory_list_summary_from_tool_output

    payload = raw
    try:
        decoded = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError, json.JSONDecodeError):
        decoded = None
    if isinstance(decoded, dict):
        payload = decoded.get('results') or decoded.get('output') or decoded.get('response') or raw
    summary = _memory_list_summary_from_tool_output(
        payload, max_items=requested_item_limit(user_text, default=max_items),
    )
    return _bounded_structured_list(summary, user_text=user_text)

def tasks_terminal_response(raw, *, user_text='', max_items=20):
    """Render bounded task rows with stable links and requested fields."""
    payload = raw
    try:
        decoded = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError, json.JSONDecodeError):
        decoded = None
    if isinstance(decoded, dict):
        payload = decoded.get('response') or decoded.get('results') or decoded.get('output') or raw
    text = str(payload or '').strip()
    rows = []
    if isinstance(decoded, dict) and 'task_rows' in decoded:
        # The owner-scoped producer supplies identities independently of
        # display prose. Never recover an identity from ambiguous text when
        # structured evidence is present.
        structured = decoded['task_rows']
        if isinstance(structured, list):
            for row in structured:
                if (
                    isinstance(row, dict)
                    and all(isinstance(row.get(key), str) for key in ('name', 'id', 'status', 'details'))
                    and re.fullmatch(r'[A-Za-z0-9_-]+', row['id'])
                    and row['status'].strip()
                ):
                    rows.append(row)
    else:
        # Historical tool results have no structured rows. Only link rows
        # with one unambiguous identity delimiter. The token excludes
        # parentheses and whitespace, so scanning remains linear.
        for line in text.splitlines():
            head_m = re.match(r'^\s*\d+\.\s', line)
            if not head_m:
                continue
            rest_line = line[head_m.end():]
            matches = re.finditer(r' \(([A-Za-z0-9_-]+)\) \u2014(?= )', rest_line)
            match = next(matches, None)
            if match is None or next(matches, None) is not None:
                continue
            details = rest_line[match.end():].split('; prompt:', 1)[0].strip()
            status = details.split(',', 1)[0].strip()
            if status not in {'active', 'paused', 'completed', 'unknown'} or ' \u2014 ' in details:
                continue
            rows.append({
                'name': rest_line[:match.start()].strip(), 'id': match[1],
                'status': status, 'details': details,
            })
    if not rows:
        return text
    daypart = next((value for value in ('morning', 'afternoon', 'evening')
                    if re.search(rf'\b{value}\b', user_text, re.I)), None)
    if daypart:
        ranges = {'morning': range(0, 12), 'afternoon': range(12, 17), 'evening': range(17, 24)}
        matched = []
        for row in rows:
            schedule = row['details'].split(', next', 1)[0]
            hours = [int(hour) for hour in re.findall(r'\b([01]?\d|2[0-3]):[0-5]\d\b', schedule)]
            if any(hour in ranges[daypart] for hour in hours):
                matched.append(row)
        rows = matched
        if not rows:
            return f'The returned task data does not confirm any {daypart} runs.'
    status_comparison = bool(re.search(
        r'\b(?:whether|if)\b[^.;\n]{0,50}\b(?:active|running|enabled)\b'
        r'[^.;\n]{0,30}\b(?:or|vs\.?|versus)\b[^.;\n]{0,30}'
        r'\b(?:paused|inactive|disabled)\b',
        user_text, re.I,
    ))
    requested_status = None if status_comparison else next((
        ('paused' if value in {'paused', 'inactive', 'disabled'} else 'active')
        for value in ('paused', 'inactive', 'disabled', 'active', 'enabled')
        if re.search(rf'\b{value}\b', user_text, re.I)
    ), None)
    if requested_status:
        rows = [row for row in rows if row['status'].casefold() == requested_status]
        if not rows:
            return f'None of the returned tasks are {requested_status}.'
    limit = requested_item_limit(user_text, default=max_items)
    names_only = bool(
        re.search(r'\b(?:just|only|first\s+few)\b[^.;\n]{0,40}\bnames?\b', user_text, re.I)
        and not re.search(
            r'\b(?:status(?:es)?|active|inactive|enabled|disabled|running|paused)\b',
            user_text, re.I,
        )
    )
    shown = []
    for row in rows[:limit]:
        value = row['details'] if daypart else row['status']
        suffix = '' if names_only else f' \u2014 {value}'
        shown.append(f'- [{row["name"]}](#task-{row["id"]}){suffix}')
    remaining = len(rows) - len(shown)
    if remaining:
        shown.append(f'- ...and {remaining} more tasks.')
    heading = f'{daypart.title()} tasks ({len(rows)}):' if daypart else f'Tasks ({len(rows)}):'
    return heading + '\n' + '\n'.join(shown)

def task_list_requires_synthesis(user_text):
    """Keep task evidence in-model when the user asks for a derived answer."""
    text = str(user_text or '')
    return bool(re.search(
        r'\b(?:which|what)\b[^?!.]{0,60}\b(?:most|least|often|frequent(?:ly)?)\b'
        r'|\bnext\s+(?:run|execution)(?:\s+times?)?\b'
        r'|\b(?:when|how\s+often)\b[^?!.]{0,50}\b(?:run|runs|execute[sd]?)\b',
        text, re.I,
    ))

def skills_terminal_response(raw, *, user_text='', max_items=20):
    """Render bounded skill inventories and search hits from tool evidence."""
    from urllib.parse import quote

    def skill_name(name):
        # Skill IDs are slugs. Keep unexpected tool text as text rather than
        # interpreting it as Markdown in a chat answer.
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*', name):
            return name
        return f'[{name}](#skill-{quote(name, safe="")})'

    payload = raw
    if isinstance(raw, str):
        try:
            decoded = json.loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError):
            decoded = None
        if isinstance(decoded, dict):
            payload = decoded
    if isinstance(payload, dict):
        payload = payload.get('results') or payload.get('response') or payload.get('output') or ''
    text = str(payload or '').strip()
    limit = requested_item_limit(user_text, default=max_items)
    search_rows = []
    for match in re.finditer(
        r'(?m)^\*\*([^*\n]+)\*\*:\s*([^\n]*)', text,
    ):
        search_rows.append((match.group(1).strip(), match.group(2).strip()))
    if search_rows:
        shown = [
            f'- {skill_name(name)}' + (f' — {summary}' if summary else '')
            for name, summary in search_rows[:limit]
        ]
        if len(search_rows) > len(shown):
            shown.append(f'- ...and {len(search_rows) - len(shown)} more matching skills.')
        return f'Skill matches ({len(search_rows)}):\n' + '\n'.join(shown)
    rows = []
    status = ''
    for line in text.splitlines():
        heading = re.match(
            r'^\s*(?:##\s+|\*\*)(Published|Drafts?)(?:\*\*)?\s*$',
            line,
            re.I,
        )
        if heading:
            status = 'Published' if heading.group(1).casefold() == 'published' else 'Drafts'
            continue
        match = re.match(r'^\s*-\s+\*\*([^*]+)\*\*(?:\s+\(([^)]+)\))?', line)
        if not match:
            match = re.match(r'^\s*-\s+([^\s:][^:]*?)(?:\s\(([^()]+)\)(?:\s*:|$)|:|$)', line)
        if match and status:
            rows.append((status, match.group(1).strip(), (match.group(2) or '').strip()))
    if not rows:
        return text
    selected = rows[:limit]
    output = [f'Skills ({len(rows)}):']
    last_status = None
    for row_status, name, category in selected:
        if row_status != last_status:
            output.append(f'\n**{row_status}**')
            last_status = row_status
        suffix = f' ({category})' if category else ''
        output.append(f'- {skill_name(name)}{suffix}')
    remaining = len(rows) - len(selected)
    if remaining:
        output.append(f'- ...and {remaining} more skills.')
    return '\n'.join(output)

def cookbook_servers_terminal_response(raw, *, user_text='', max_items=12):
    """Render configured server rows instead of a contentless acknowledgement."""
    text = str(raw or '').strip()
    if not text:
        return ''
    lines = [line.rstrip() for line in text.splitlines() if line.strip()]
    rows = [line for line in lines if line.lstrip().startswith('- ')]
    if not rows:
        return text
    limit = requested_item_limit(user_text, default=max_items)
    heading = next((line for line in lines if 'configured server' in line.casefold()), 'Configured servers:')
    shown = rows[:limit]
    remaining = max(0, len(rows) - len(shown))
    if remaining:
        shown.append(f'- ...and {remaining} more configured servers.')
    if re.search(r'\b(?:status|statuses|online|offline|health|reachable)\b', user_text, re.I):
        shown.append('Live online/offline health is not included in this configuration list.')
    return '\n'.join([heading, *shown])

def contentless_final_response(content):
    """Recognize answer announcements that contain no answer payload."""
    normalized = re.sub(r'\s+', ' ', str(content or '')).strip().rstrip('.!?').casefold()
    return bool(re.fullmatch(
        r"(?:here(?:'s| is)\s+)?(?:(?:a|the)\s+)?(?:concise\s+|brief\s+)?"
        r"(?:summary|answer|response)(?:\s+of\s+the\s+requested\s+information)?",
        normalized,
    ))

def action_promise_response(content):
    """Recognize a short promise to do work that contains no result yet.

    Fenced code blocks are stripped before the word count and the verb match,
    so a promise followed by a code block (e.g. "I will browse Google Maps ..."
    plus a requests/BeautifulSoup snippet and no tool call) still counts as an
    action promise. The caller only reaches this when no tool call was made.
    """
    without_code = re.sub(
        r'\s+', ' ', re.sub(r'```.*?```', ' ', str(content or ''), flags=re.DOTALL)
    ).strip()
    if not without_code or len(without_code.split()) > 48:
        return False
    if re.search(r'\b(?:answer|result|score|served|created|saved)\s*:', without_code, re.I):
        return False
    return bool(re.match(
        r"^(?:okay[,.:]?\s*)?(?:let me|i(?:'ll| will)|next[,.:]?\s+i(?:'ll| will))\s+"
        r"(?:now\s+)?(?:inspect|extract|read|check|review|analy[sz]e|verify|open|"
        r"search|look|create|write|render|run|use|continue|finish|provide|"
        r"browse|find|fetch|visit|navigate|go|get|scrape)\b",
        without_code,
        re.I,
    ))

def note_search_result_empty(value):
    """Recognize a successful notes locator that returned no candidates."""
    text = str(value or '').strip()
    try:
        decoded = json.loads(text)
    except (TypeError, ValueError, json.JSONDecodeError):
        decoded = None
    if isinstance(decoded, dict):
        text = str(decoded.get('response') or decoded.get('results') or decoded.get('output') or '')
    return bool(re.fullmatch(r'(?:no notes? found\.?|found 0 notes?\.?)', " ".join(text.split()), re.I))


@dataclass(frozen=True)
class CompactEntityProjection:
    links: tuple[tuple[str, str], ...]
    removed_links: tuple[str, ...]
    calendar_confirmation: str | None
    response: str | None
    research_started: bool


@dataclass(frozen=True)
class NoteLocatorProjection:
    response: str
    recovery_messages: tuple[str, ...]
    search_recovery_attempted: bool


def project_note_locator(
    output, user_text, action, response, *, round_number, round_limit,
    search_recovery_attempted, locator_followup, search_result_empty,
):
    """Keep note locators distinct from content reads and bounded empty retries."""
    recovery = []
    followup = locator_followup(output, user_text=user_text)
    if followup:
        if round_number < round_limit:
            response = ''
            recovery.append(followup)
        else:
            response = 'I found a note, but could not read its content in this turn.'
    if (
        action in {'search', 'find'} and search_result_empty(output)
        and not search_recovery_attempted and round_number < round_limit
    ):
        search_recovery_attempted = True
        response = ''
        recovery.append(
            'The note search returned no candidates. Retry once with fewer, '
            'broader user-grounded keywords, or report that no match exists. '
            'Do not open an unrelated note from an older list.'
        )
    return NoteLocatorProjection(response, tuple(recovery), search_recovery_attempted)


def project_compact_entity_result(
    tool_type, args, result, output, *, failed, proposal_count, turn_contract,
):
    """Project backend-confirmed entities without owning history or effects."""
    entity_result_links = {}
    removed_links = []
    calendar_create_confirmation = None
    structured_terminal_response = None
    research_started = False
    if not failed and tool_type == 'manage_notes':
        action = str(args.get('action') or '').replace('-', '_').casefold()
        note_id = str(result.get('note_id') or '')
        if action in {'add', 'create', 'new', 'save', 'update'} and re.fullmatch(r'[A-Za-z0-9_-]+', note_id):
            target = f'/#open=notes&note={note_id}'
            entity_result_links[target] = f'[Open note]({target})'
            if (
                action in {'add', 'create', 'new', 'save'}
                and proposal_count == 1
                and set(getattr(turn_contract, 'capabilities', ()) or ()) == {'notes'}
                and set(turn_contract.required) <= {'manage_notes'}
                and isinstance(args.get('checklist_items'), list)
            ):
                # The write result already proves creation and owns
                # navigation; no extra model pass to paraphrase it.
                structured_terminal_response = f'Saved your checklist. [Open note]({target})'
    if not failed and tool_type == 'manage_calendar':
        # Only backend-confirmed entity IDs can become links.
        uid = str(result.get('uid') or '')
        if uid and re.fullmatch(r'[A-Za-z0-9_-]+', uid) and result.get('anchor'):
            target = f'#event-{uid}'
            entity_result_links[target] = f'[Open calendar event]({target})'
        action = str(args.get('action') or '').replace('-', '_').casefold()
        if (action == 'create_event' and result.get('dtstart')
                and result.get('anchor') and result.get('response')
                and re.fullmatch(r'[A-Za-z0-9_-]+', uid)):
            calendar_create_confirmation = str(result['response'])
        if action in {'delete', 'delete_event'}:
            deleted_uid = str(args.get('uid') or str(result.get('response', '')).removeprefix('Deleted event '))
            removed_target = f'#event-{deleted_uid.split("::", 1)[0]}'
            entity_result_links.pop(removed_target, None)
            removed_links.append(removed_target)
    if not failed and tool_type == 'trigger_research':
        sid = str(result.get('research_session_id') or '')
        if re.fullmatch(r'[A-Za-z0-9_-]+', sid):
            target = f'#research-{sid}'
            entity_result_links[target] = f'[Open research progress]({target})'
            # Research is asynchronous. Do not give the model
            # another prose round here: small/local models
            # often invent an answer from prior knowledge
            # immediately after successfully starting the job.
            structured_terminal_response = output
            if result.get('ui_event') == 'research_started':
                research_started = True
    return CompactEntityProjection(
        tuple(entity_result_links.items()), tuple(removed_links),
        calendar_create_confirmation, structured_terminal_response, research_started,
    )


def prior_collection_repeat_answer(user_text, history,
    *,
    calendar_terminal_response,
    canonical,
    cookbook_servers_terminal_response,
    documents_terminal_response,
    json,
    memory_terminal_response,
    notes_terminal_response,
    re,
    requested_item_limit,
    skills_terminal_response,
    tasks_terminal_response,
):
    """Re-render an explicit list repeat from the latest typed tool evidence.

    This is a presentation operation, not a new private-data read.  Keeping it
    canonical avoids asking a small model to copy structured rows it already
    received, a path that can silently emit a heading with no items or invent
    a new filter on an otherwise exact repeat.
    """
    text = str(user_text or '')
    action_text = re.sub(
        r"\b(?:(?:do|does|did)\s+not|don['’]?t|dont|never|without)\b[^.!?;\n]*",
        '',
        text,
        flags=re.I,
    )
    if re.search(
        r'\b(?:do|run|re-?run|execute|perform)\s+(?:that|this|the\s+(?:list|query|check))\b'
        r'[^.!?]{0,80}\b(?:again|agian|agen|once\s+more)\b',
        text,
        re.I,
    ):
        # This asks to repeat the data operation, not merely re-display the
        # prior rows. Keep the tool available for a fresh read.
        return ''
    linked_repeat = bool(
        re.search(r'\b(?:keep|show|list|give)\b[^.!?]{0,80}\b(?:em|them|those|it)\b', text, re.I)
        and re.search(r'\b(?:as\s+)?(?:clickable\s+)?links?\b', text, re.I)
    )
    display_reformat = bool(
        requested_item_limit(text, default=None) is not None
        and re.search(r'\b(?:titles?|names?|items?|entries?|results?|statuses?|states?)\b', text, re.I)
        and re.search(r'\b(?:just|only|max(?:imum)?|at\s+most|first|top|cap|limit)\b', text, re.I)
        and not re.search(
            r'\b(?:open|view|read|delete|remove|edit|change|create|add)\b',
            re.sub(r'\bread[- ]only\b', '', action_text, flags=re.I),
            re.I,
        )
    )
    if not (linked_repeat or display_reformat or (
        re.search(r'\b(?:again|agian|agen|once\s+more|same|before|repeat)\b', text, re.I)
        and re.search(
            r'\b(?:list|titles?|names?|items?|entries?|ones?|those|them|again|agian|agen)\b',
            text,
            re.I,
        )
        and not re.search(r'\b(?:open|view|read\s+(?:the\s+)?(?:first|second|third)|delete|remove|edit|change)\b', action_text, re.I)
    )):
        return ''

    calls = {}
    candidates = []
    list_actions = {
        'manage_calendar': {'list', 'list_events'},
        'manage_documents': {'list'},
        'manage_memory': {'list'},
        'manage_notes': {'list'},
        'manage_skills': {'list', 'index'},
        'manage_tasks': {'list'},
        'list_cookbook_servers': {''},
        'list_sessions': {''},
    }
    for message in history or ():
        if not isinstance(message, dict):
            continue
        if message.get('role') == 'assistant':
            for call in message.get('tool_calls') or ():
                function = call.get('function') or {}
                try:
                    args = json.loads(function.get('arguments') or '{}')
                except (TypeError, ValueError, json.JSONDecodeError):
                    args = {}
                calls[call.get('id')] = (canonical(function.get('name', '')), args)
            continue
        if message.get('role') != 'tool':
            continue
        call = calls.get(message.get('tool_call_id'))
        if not call:
            continue
        name, args = call
        action = str(args.get('action') or '').replace('-', '_').casefold()
        if action not in list_actions.get(name, set()):
            continue
        raw = str(message.get('content') or '')
        try:
            decoded = json.loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError):
            decoded = None
        if isinstance(decoded, dict) and (
            decoded.get('error') or decoded.get('exit_code') not in (None, 0)
        ):
            continue
        candidates.append((name, raw))
    if not candidates:
        return ''
    name, raw = candidates[-1]
    try:
        decoded = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        decoded = None
    if decoded is None and name == 'list_sessions' and isinstance(raw, str):
        # Large session inventories are intentionally clipped before they are
        # persisted into model history, which can leave the surrounding JSON
        # string unterminated. Recover only the already-returned display text;
        # never infer or regenerate missing rows.
        prefix = re.match(r'\s*\{\s*"(?:results|response|output)"\s*:\s*"', raw)
        if prefix:
            encoded = raw[prefix.end():].split('\n[Tool result truncated at ', 1)[0]
            while encoded.endswith('\\'):
                encoded = encoded[:-1]
            try:
                decoded = {'results': json.loads('"' + encoded + '"')}
            except (TypeError, ValueError, json.JSONDecodeError):
                decoded = None
    payload = (
        decoded.get('results') or decoded.get('response') or decoded.get('output') or raw
        if isinstance(decoded, dict) else raw
    )
    # Clean-v3 persists the exact bounded rows shown to the user as tool
    # evidence.  If that canonical linked form is already present, preserve
    # those rows directly rather than feeding them back through a parser for
    # the backend's different raw syntax.
    if re.search(r'#(?:note|memory|event|task|session)-', str(payload), re.I):
        visible = str(payload).split('<!-- ody-more-', 1)[0].rstrip()
        lines = visible.splitlines()
        linked_rows = [
            line for line in lines
            if re.match(
                r'^\s*(?:-\s+|(?:📝|☑️?)\s+).*#(?:note|memory|event|task|session)-',
                line,
                re.I,
            )
        ]
        limit = requested_item_limit(text, default=len(linked_rows))
        if linked_rows and len(linked_rows) <= limit:
            return visible
        if linked_rows:
            heading = next((line for line in lines if line.strip()), '')
            return '\n'.join([heading, *linked_rows[:limit]])
    renderers = {
        'manage_calendar': calendar_terminal_response,
        'manage_documents': documents_terminal_response,
        'manage_memory': memory_terminal_response,
        'manage_notes': notes_terminal_response,
        'manage_skills': skills_terminal_response,
        'manage_tasks': tasks_terminal_response,
        'list_cookbook_servers': cookbook_servers_terminal_response,
    }
    renderer = renderers.get(name)
    return renderer(payload, user_text=text) if renderer else str(payload).strip()


def bounded_search_observation(output, budget=8000):
    from src.search_passages import bounded_search_observation as compact
    return compact(output, budget)


#: Tools whose output is a log: the reason for a failure is at its end.
COMMAND_TOOLS = frozenset({'bash', 'python', 'host_shell', 'manage_bg_jobs'})


def _command_observation(output, budget=8000):
    """Fit a command's result in the budget without losing the end of its output."""
    if isinstance(output, str):
        return clip_middle(output, budget)
    texts = [key for key in ('output', 'stdout', 'stderr', 'error') if isinstance(output.get(key), str)]
    room = budget
    while True:
        # Encoding makes text longer by an amount that depends on the text, so
        # shorten the output until the whole record fits.
        encoded = json.dumps({**output, **{key: clip_middle(output[key], room) for key in texts}},
                             ensure_ascii=False)
        if len(encoded) <= budget or room < 200:
            return encoded
        room = min(room - 100, room * budget // len(encoded))


def preview_tool_result_text(result, tool, args):
    """Preserve failure evidence before applying the observation budget."""
    if result.get('settlement_message'):
        return str(result['settlement_message'])[:8000]
    if canonical(tool) == 'private_browser':
        from src.browser_observation import compact_browser_observation
        return compact_browser_observation(result)
    output = result.get('output') or result.get('error') or result
    if canonical(tool) == 'edit_document' and result.get('doc_id') and not result.get('error'):
        output = {
            'action': 'edit', 'applied': result.get('applied', 0),
            'skipped': result.get('skipped', 0), 'version': result.get('version'),
            'partial': bool(result.get('partial')),
        }
        saved_content = result.get('content')
        if not result.get('partial') and isinstance(saved_content, str) and len(saved_content) <= 4000:
            output['current_content'] = saved_content
            output['content_state'] = 'Saved source after these edits; earlier FIND text may no longer exist.'
        if result.get('partial'):
            output.update({
                'rejected': result['rejected'], 'invalid_edits': result['invalid_edits'],
                'instruction': 'The valid edits are already saved. Retry only the rejected FIND '
                               'entries with exact unique source text from the refreshed active '
                               'document. Do not resend successful entries or claim completion yet.',
            })
        elif editor_batch_continues('edit_document', args):
            output['instruction'] = 'This batch is saved. Continue with the next unaffected passages.'
    elif canonical(tool) == 'suggest_document' and result.get('doc_id') and not result.get('error'):
        output = {
            'action': 'suggest', 'count': result.get('count', 0),
            'finds': [item.get('find') for item in result.get('suggestions', [])],
            'partial': bool(result.get('partial')),
            'invalid_suggestions': result.get('invalid_suggestions', []),
            'instruction': 'Valid suggestions are already queued for review. Continue with '
                           'different affected passages, and repair only rejected FINDs.'
                           if result.get('partial') or editor_batch_continues(tool, args) else
                           'Suggestions are queued for review.',
        }
    if result.get('error') or result.get('exit_code') not in (None, 0):
        # A nonempty stdout is not proof of success. This text is also the
        # model's saved tool message; SSE-only status cannot inform follow-ups.
        # Put the status first so a long output cannot truncate it away.
        output = {'exit_code': result.get('exit_code', 1), 'error': result.get('error'), **result}
    elif (canonical(tool) == 'manage_skills' and args.get('action') in {'list', 'index'}
            and not result.get('error') and not result.get('output')
            and isinstance(result.get('results'), str)):
        output = result['results']
    elif canonical(tool) == 'manage_tasks' and 'task_rows' in result and output is result:
        # Keep the existing bounded model observation; the terminal renderer
        # consumes the structured rows directly, without JSON truncation.
        output = {key: value for key, value in result.items() if key != 'task_rows'}
    elif (
        canonical(tool) == 'manage_memory'
        and str(args.get('action') or '').replace('-', '_').casefold() in {'list', 'index'}
        and not result.get('error')
        and isinstance(result.get('results'), str)
    ):
        # Keep the row-oriented payload parseable. JSON-encoding hundreds of
        # entries before the observation cap can cut inside a quoted string,
        # leaving neither the model nor canonical renderer usable evidence.
        output = result['results']
    if canonical(tool) in COMMAND_TOOLS:
        output = _command_observation(output)
    output = output if isinstance(output, str) else json.dumps(output, ensure_ascii=False)
    if canonical(tool) == 'web_search' and not result.get('error') and result.get('exit_code') in (None, 0):
        output = bounded_search_observation(output)
    if len(output) > 8000:
        output = output[:8000] + '\n[Tool result truncated at 8000 characters.]'
    return output
