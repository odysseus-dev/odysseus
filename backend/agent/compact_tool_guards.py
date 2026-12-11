"""Stateless semantic guard sequencing for the compact preview engine.

The engine retains stateful outcomes (budgets, suppression, recovery, and public
errors). This module owns only ordered semantic validation and repeat-scope
classification. Callbacks are supplied per invocation so legacy monkeypatches
of the engine validators remain live.
"""
from __future__ import annotations

import os
import json
import re
from dataclasses import dataclass
from typing import Any, Callable

from src.tool_capabilities import ToolEffect


@dataclass(frozen=True)
class CompactSemanticGuardDependencies:
    """Live semantic validators in their compatibility-preserving order."""

    normalized_native_argument_error: Callable[..., Any]
    draft_contact_evidence_error: Callable[..., Any]
    dependent_write_prerequisite_error: Callable[..., Any]
    email_identifier_error: Callable[..., Any]
    youtube_reference_error: Callable[..., Any]
    note_referent_error: Callable[..., Any]
    research_referent_error: Callable[..., Any]
    active_document_revision_quality_error: Callable[..., Any]
    document_suggestion_quality_error: Callable[..., Any]


def youtube_reference_error(name, args, *, canonical, user_text='', history=()):
    """Require observed or user supplied video identities for video readers."""
    if canonical(name) != 'youtube_tool' or args.get('action') == 'latest_channel_video':
        return ''
    target = str(args.get('video_id') or args.get('video_url') or args.get('url') or '')
    match = re.search(r'(?:v=|youtu\.be/|/(?:shorts|embed|live)/)([A-Za-z0-9_-]{11})(?![A-Za-z0-9_-])', target)
    video_id = match[1] if match else target if re.fullmatch(r'[A-Za-z0-9_-]{11}', target) else ''
    if not video_id:
        return ''
    evidence = [str(user_text or '')]
    for message in history:
        role = message.get('role')
        if role not in {'user', 'tool'} or message.get('_harness_control'):
            continue
        if role == 'user' and (message.get('metadata') or {}).get('trusted') is False:
            continue
        content = str(message.get('content') or '')
        if role == 'tool':
            try:
                parsed = json.loads(content)
            except (ValueError, TypeError):
                parsed = {}
            if isinstance(parsed, dict) and (parsed.get('error') or parsed.get('exit_code') not in (None, 0)):
                continue
            if '[stderr]' in content:
                continue
        evidence.append(content)
    if any(re.search(r'(?<![A-Za-z0-9_-])' + re.escape(video_id) + r'(?![A-Za-z0-9_-])', text)
           for text in evidence):
        return ''
    return ('Unresolved video target: this ID was not supplied by the user or observed in a successful '
            'tool result. Do not guess it from the title. Open/read the referenced browser link or '
            'call youtube_tool latest_channel_video for the observed channel, then use its returned ID.')


def email_identifier_error(name, args, *, canonical, existing_message_tools,
                           successful_email_identifiers, user_text='', history=()):
    """Reject invented IDs for operations on an existing email message."""
    if canonical(name) not in existing_message_tools:
        return None
    known = successful_email_identifiers(history)
    for kind in ('uid', 'message_id'):
        identifier = str(args.get(kind) or '').strip()
        if not identifier:
            continue
        placeholder = bool(
            (len(identifier) >= 3 and identifier[0] == '<' and identifier[-1] == '>' and '>' not in identifier[1:-1])
            or identifier.casefold() in {
                'uid', 'id', 'message-id', 'message_id', 'msg-id', 'msg_id',
                'unknown', 'placeholder', '1',
            }
        )
        supplied_by_user = identifier in str(user_text or '')
        if placeholder and not supplied_by_user:
            return f'{kind} must be an exact identifier from a successful email result; placeholders are not executable.'
        if identifier not in known[kind] and not supplied_by_user:
            return f'{kind} {identifier!r} was not returned by a successful email result or supplied by the user.'
    return None


def note_referent_error(name, args, *, canonical, note_search_result_empty,
                        user_text='', history=()):
    """Reject a note referent when its latest search returned no candidates."""
    if canonical(name) != 'manage_notes' or not isinstance(args, dict):
        return None
    action = str(args.get('action') or '').replace('-', '_').casefold()
    if action != 'view' or not re.search(
        r'\b(?:that|this)\s+one\b|\b(?:it|that|the\s+result)\b',
        str(user_text or ''), re.I,
    ):
        return None
    calls = {}
    latest_locator = None
    for message in history or ():
        if not isinstance(message, dict):
            continue
        if message.get('role') == 'assistant':
            for call in message.get('tool_calls') or ():
                function = call.get('function') or {}
                try:
                    call_args = json.loads(function.get('arguments') or '{}')
                except (TypeError, ValueError, json.JSONDecodeError):
                    continue
                if canonical(function.get('name')) == 'manage_notes':
                    calls[call.get('id')] = call_args
        elif message.get('role') == 'tool' and message.get('tool_call_id') in calls:
            call_args = calls[message['tool_call_id']]
            call_action = str(call_args.get('action') or '').replace('-', '_').casefold()
            if call_action in {'list', 'search', 'find'}:
                latest_locator = (call_action, str(message.get('content') or ''))
    if latest_locator and latest_locator[0] in {'search', 'find'} and note_search_result_empty(latest_locator[1]):
        return (
            'The latest note search returned no candidates, so this reference has no note to open. '
            'Do not reuse an older list item; report the empty result or ask which note was intended.'
        )
    return None


def research_referent_error(name, args, *, canonical, user_text='', history=()):
    """Reject a research referent when its latest search returned no candidates."""
    if canonical(name) != 'manage_research':
        return None
    action = str(args.get('action') or '').replace('-', '_').casefold()
    if action not in {'read', 'open', 'view', 'get'} or not re.search(
        r'\b(?:that|this)\s+(?:one|report)\b', str(user_text or ''), re.I,
    ):
        return None
    calls = {}
    latest = None
    for message in history or ():
        if not isinstance(message, dict):
            continue
        if message.get('role') == 'assistant':
            for call in message.get('tool_calls') or ():
                function = call.get('function') or {}
                try:
                    parsed = json.loads(function.get('arguments') or '{}')
                except (TypeError, ValueError, json.JSONDecodeError):
                    continue
                if canonical(function.get('name', '')) == 'manage_research':
                    calls[call.get('id')] = parsed
        elif message.get('role') == 'tool' and message.get('tool_call_id') in calls:
            call_args = calls[message['tool_call_id']]
            if str(call_args.get('action') or '').casefold() == 'list' and call_args.get('search'):
                latest = str(message.get('content') or '')
    if latest and re.search(r'\bno\s+research\s+found\b', latest, re.I):
        return (
            'The latest research search returned no candidates, so this reference has no '
            'report to open. Do not reuse an unrelated older report.'
        )
    return None


def semantic_repeat_scope(name, args, *, canonical):
    """Identify narrow repeated actions whose changing text hides one intent."""
    tool = canonical(str(name or ''))
    if not isinstance(args, dict):
        return None
    if tool == 'write_file':
        raw_path = str(args.get('path') or '').strip()
        if raw_path:
            return ('write_target', os.path.normpath(raw_path))
    if tool == 'inspect_media':
        raw_path = str(args.get('path') or '').strip()
        suffix = os.path.splitext(raw_path.casefold())[1]
        if raw_path and suffix in {'.jpg', '.jpeg', '.png', '.webp', '.gif', '.bmp'}:
            query = re.sub(r'\s+', ' ', str(args.get('query') or '')).strip().casefold()
            try:
                max_dimension = int(args.get('max_dimension') or 0)
            except (TypeError, ValueError):
                max_dimension = 0
            return ('still_image_inspection', os.path.normpath(raw_path), query, max_dimension)
    if tool == 'bash':
        lowered = str(args.get('command') or '').casefold()
        image_glob = re.search(r'\*\.(?:jpe?g|png|webp|gif|bmp)', lowered)
        filename_probe = (
            'find ' in lowered and 'grep ' in lowered
            and ('echo "$1"' in lowered or "echo '$1'" in lowered)
        )
        if image_glob and filename_probe:
            return ('media_filename_inference', 'bash')
    return None


_BATCH_SIDE_EFFECTS = frozenset({
    ToolEffect.WRITE_PRIVATE, ToolEffect.WRITE_WORKSPACE, ToolEffect.EXECUTE_CODE,
    ToolEffect.EXTERNAL_SIDE_EFFECT, ToolEffect.DESTRUCTIVE, ToolEffect.ADMIN_CHANGE,
    ToolEffect.UI_SIDE_EFFECT})
