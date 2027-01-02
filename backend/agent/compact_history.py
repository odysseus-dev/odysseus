"""Project compact conversation history with retained source provenance."""

import base64
import copy
import json
import os

from backend.agent.compact_evidence import web_source_links
from backend.agent.compact_tool_surface import canonical
from core.models import saved_context_message
from src.prompt_security import untrusted_context_message
from src.tool_capabilities import (
    ResultIntegrity,
    capabilities_for_action,
    stored_result_is_self_derived,
    stored_result_source,
)
from src.tool_history import context_carriers, replayed_gate_sources


def multimodal_image_count(messages):
    """Count image blocks without logging URLs or payloads."""
    return sum(
        1
        for message in messages or []
        for block in (message.get('content') if isinstance(message.get('content'), list) else [])
        if isinstance(block, dict) and block.get('type') == 'image_url'
    )


def _rehydrate_recent_image(message, metadata, owner, *, max_images=3, max_bytes=12 * 1024 * 1024):
    """Restore recent owner-checked image refs for a multimodal follow-up."""
    if not owner:
        return 'no_owner'
    if isinstance(message.get('content'), list):
        return 'already_multimodal' if multimodal_image_count([message]) else 'list_without_image'
    attachments = (metadata or {}).get('attachments') or []
    if not isinstance(attachments, list) or not attachments:
        return 'no_references'
    from src.tool_utils import get_upload_handler
    handler = get_upload_handler()
    if handler is None:
        return 'no_upload_handler'
    blocks = [{'type': 'text', 'text': str(message.get('content') or '')}]
    used = 0
    for item in attachments[:max_images]:
        if not isinstance(item, dict):
            continue
        upload_id = str(item.get('id') or item.get('attachment_id') or '')
        if not upload_id:
            continue
        try:
            info = handler.resolve_upload(upload_id, owner=owner, allow_admin=False)
        except Exception:
            continue
        if not info:
            continue
        path = info.get('path')
        mime = str(info.get('mime') or item.get('mime') or '')
        name = str(info.get('name') or item.get('name') or upload_id)
        if not path or not os.path.isfile(path) or not handler.is_image_file(name, mime):
            continue
        size = os.path.getsize(path)
        if size <= 0 or used + size > max_bytes:
            continue
        try:
            with open(path, 'rb') as fh:
                encoded = base64.b64encode(fh.read()).decode('ascii')
        except OSError:
            continue
        image_mime = mime if mime.startswith('image/') else 'image/png'
        blocks.append({'type': 'image_url', 'image_url': {'url': f'data:{image_mime};base64,{encoded}'}})
        blocks.append({'type': 'text', 'text': f'Uploaded image reference: odysseus://attachment/{upload_id}'})
        used += size
    if len(blocks) > 1:
        message['content'] = blocks
        return 'rehydrated'
    return 'unresolved_reference'


def _conversation_user_text(content):
    """Return persisted-size user text; image bytes come from attachment refs."""
    if not isinstance(content, list):
        return copy.deepcopy(content)
    texts = [
        str(block.get('text') or '')
        for block in content
        if isinstance(block, dict) and block.get('type') == 'text'
    ]
    return '\n'.join(texts).strip()


def text_only_clean_trace(messages):
    """Copy a native trace without replaying inline media bytes into later turns."""
    cleaned = copy.deepcopy(list(messages or ()))
    for message in cleaned:
        content = message.get('content') if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        texts = [
            str(block.get('text') or '').strip()
            for block in content
            if isinstance(block, dict) and block.get('type') == 'text'
            and str(block.get('text') or '').strip()
        ]
        message['content'] = '\n'.join(texts) or '[Prior visual evidence omitted; use its tool text.]'
    return cleaned


def recent_source_reference_context(group):
    """Project observed source references without replaying article bodies."""
    calls = {}
    links = {}
    for message in group:
        if message.get('role') == 'assistant':
            for call in message.get('tool_calls') or ():
                calls[call.get('id')] = canonical((call.get('function') or {}).get('name', ''))
        elif (message.get('role') == 'tool'
              and calls.get(message.get('tool_call_id')) in {'web_search', 'web_fetch'}):
            for url, label in web_source_links(message.get('content'), max_items=12):
                links[url] = label
    if not links:
        return None
    return untrusted_context_message(
        'previous turn source references',
        'Previous request: ' + str(group[0].get('content') or '')[:500]
        + '\nObserved sources (references, not page-content evidence):\n'
        + '\n'.join(list(links.values())[:12]),
    )


def _result_is_non_system(tool_name, arguments):
    return capabilities_for_action(tool_name, arguments).result_integrity is not ResultIntegrity.SYSTEM


def tool_result_provenance(tool_name, arguments, arms_gate):
    """Provenance stored next to a native tool result, same rule as tool_history.

    ``arms_gate`` is the decision the live run made for this result. Non-system
    content is labelled untrusted even when it did not arm the gate.
    """
    if not (arms_gate or _result_is_non_system(tool_name, arguments)):
        return None
    return {
        'trusted': False,
        'source': f'tool result: {tool_name}',
        'tool_gate_untrusted': bool(arms_gate),
    }


def _recorded_gate_decision(message):
    """The stored arm decision of a replayed tool message, or None if unusable.

    Only the exact shape written by :func:`tool_result_provenance` counts. Any
    other metadata (missing, mistyped, claiming the content is trusted) is not
    a record. The caller treats a stored ``False`` as no evidence at all.
    """
    metadata = message.get('metadata')
    if (
        isinstance(metadata, dict)
        and metadata.get('trusted') is False
        and isinstance(metadata.get('tool_gate_untrusted'), bool)
    ):
        return metadata['tool_gate_untrusted']
    return None


def _bound_workspace_claims(message):
    from src.observation_provenance import projection_bound

    metadata = message.get('metadata')
    if (isinstance(metadata, dict) and metadata.get('trusted') is False
            and metadata.get('tool_gate_untrusted') is True
            and projection_bound(metadata.get('gate_provenance'), message.get('content'))):
        return metadata['gate_provenance']['claims']
    return None


def replayed_history_gate_messages(replayed):
    """Metadata-only messages for replayed observations that arm the tool gate.

    *replayed* is the model-visible history built by :func:`conversation`, so an
    observation that trimming dropped has no effect here and nothing outlives
    its presence in the request. Each replayed tool result keeps the decision
    its live run recorded only as far as arming: a stored does-not-arm record
    is unsigned and ignored. Historical identities, arguments and result shapes
    cannot establish provenance, so every retained tool observation arms.

    The returned messages carry only a source label and the untrusted marker,
    built here. Nothing is copied from stored metadata, so a stored record can
    neither carry an approval marker nor any other authority into the run.
    """
    from src.observation_provenance import bind_projection
    from src.tool_capabilities import gate_sources

    calls = {}
    carriers = []

    def carry(*sources, claims=None):
        # In the order of the history: whether private data was read after
        # outside text decides what may still run without a question.
        for source in sources:
            metadata = {'trusted': False, 'source': source, 'tool_gate_untrusted': True}
            if claims is not None:
                metadata['gate_provenance'] = bind_projection('', claims)
            carriers.append({'role': 'user', 'content': '', 'metadata': metadata})

    for message in replayed:
        if not isinstance(message, dict):
            carry('malformed history')
            continue
        role = message.get('role')
        if role == 'assistant':
            carried = (message.get('metadata') or {}).get('replayed_gate_sources')
            if isinstance(carried, list):
                # Set by conversation() for a retained primary-engine turn. A stored
                # row could only add to the gate with it, never lift it.
                carry(*(s for s in carried if isinstance(s, str) and s.strip()))
            proposed = message.get('tool_calls')
            for call in proposed if isinstance(proposed, list) else ():
                function = call.get('function') if isinstance(call, dict) else None
                if isinstance(function, dict) and isinstance(call.get('id'), str):
                    calls[call['id']] = (function.get('name'), function.get('arguments'))
            continue
        claims = _bound_workspace_claims(message)
        if claims is not None:
            # The server's own projection of signed workspace observations. Keep
            # arming, and keep the claims (re-bound to the carrier) so the copy
            # does not turn a workspace observation into an external one.
            carry(*(gate_sources(message['metadata']) or ['tool result']), claims=claims)
            continue
        if role == 'tool':
            call_id = message.get('tool_call_id')
            name, arguments = calls.get(call_id, (None, None)) if isinstance(call_id, str) else (None, None)
            known = isinstance(name, str) and name.strip() and isinstance(arguments, str)
            # A stored record is unsigned, so only a stored True is honoured; a
            # stored False is a claim the server cannot check. The identity and
            # arguments are unsigned too, so no stored result establishes its
            # own provenance. An untied result also fails closed.
            armed = _recorded_gate_decision(message) is True or (
                _result_is_non_system(name, arguments)
                or not stored_result_is_self_derived(arguments, message.get('content') or '')
                if known else True)
            if armed:
                source = stored_result_source(name, message.get('metadata'))
                carry(f'tool result: {source}' if isinstance(name, str) and name else 'tool result')
            continue
        metadata = message.get('metadata')
        if (
            isinstance(metadata, dict)
            and metadata.get('trusted') is False
            and metadata.get('tool_gate_untrusted') is True
        ):
            # Untrusted context wrapped by this module for a later turn (source
            # references, background research, tool visual evidence).
            carry(*(gate_sources(metadata) or ['replayed context']))
    return carriers


def _untrusted_user_metadata(metadata):
    if not isinstance(metadata, dict) or metadata.get('trusted') is not False:
        return {}
    return {'metadata': {key: copy.deepcopy(metadata[key]) for key in
                         ('trusted', 'source', 'tool_gate_untrusted', 'gate_provenance')
                         if key in metadata}}


def conversation(history_session, messages, *, owner=None, diagnostics=None):
    """Retain complete native call/result groups from server-owned turn metadata."""
    # These are current-turn, owner-scoped memories selected upstream. Do not
    # recover them from old traces: memory may now be disabled or deleted.
    memory_context = [copy.deepcopy(message) for message in messages
                      if message.get('role') == 'user'
                      and (message.get('metadata') or {}).get('source') in {
                          'saved memory: pinned context', 'saved memory: retrieved context',
                      }
                      and (message.get('metadata') or {}).get('trusted') is False]
    saved_context = []
    groups = []
    prose_gate_sources = {}
    for item in getattr(history_session, 'history', []) or []:
        role = item.get('role') if isinstance(item, dict) else getattr(item, 'role', None)
        content = item.get('content') if isinstance(item, dict) else getattr(item, 'content', '')
        metadata = item.get('metadata', {}) if isinstance(item, dict) else getattr(item, 'metadata', {})
        source_message = saved_context_message(role, content, metadata)
        if source_message:
            saved_context.append(source_message)
        elif role == 'user':
            # Never size/trim history with raw base64 image data. The metadata
            # is the durable source and is owner-checked below after whole-turn
            # trimming has selected the retained conversation window.
            groups.append([{'role': 'user', 'content': _conversation_user_text(content),
                            **_untrusted_user_metadata(metadata), '_attachment_metadata': metadata or {}}])
        elif role == 'assistant' and groups:
            from src.background_tool_jobs import background_result_context
            groups[-1].extend(background_result_context(metadata))
            if ((metadata or {}).get('trusted') is False
                    and (metadata or {}).get('tool_gate_untrusted') is True):
                groups[-1].append({'role': 'user', 'content': '', 'metadata': {
                    'trusted': False, 'source': 'merged assistant context',
                    'tool_gate_untrusted': True,
                }})
            stored = {'role': 'assistant', 'content': content, 'metadata': metadata}
            saved = (metadata or {}).get('clean_v3_turn')
            if isinstance(saved, list):
                saved_trace = [*context_carriers(stored), *text_only_clean_trace(saved)]
                groups[-1].extend(saved_trace)
                # A stored compact trace can omit results still present in the
                # primary record. Its presence is not evidence that it carries
                # all provenance. When it misses a positive source, add those of
                # the primary record in their order, and keep them inside this
                # same trimmable conversation group.
                represented = {m['metadata']['source']
                               for m in replayed_history_gate_messages(saved_trace)}
                recorded = replayed_gate_sources(stored)
                if not represented.issuperset(recorded):
                    groups[-1].extend({'role': 'user', 'content': '', 'metadata': {
                        'trusted': False, 'source': source, 'tool_gate_untrusted': True,
                    }} for source in recorded)
                # Native trace metadata owns tool protocol continuity, while
                # the persisted assistant row owns what the user actually saw.
                # Structured renderers can finish after the trace was captured,
                # so retain that visible answer unless it is already present.
                visible = str(content or '').strip()
                if visible and not any(
                    message.get('role') == 'assistant'
                    and str(message.get('content') or '').strip() == visible
                    for message in saved if isinstance(message, dict)
                ):
                    groups[-1].append({'role': 'assistant', 'content': content})
            else:
                prose = {'role': 'assistant', 'content': content}
                # A primary-engine turn stores tool_events, which this engine does
                # not replay: the model sees only the prose built from them. The
                # untrusted observations behind it still arm the gate while the turn
                # stays in the window, so a switch of engine does not drop them.
                gate_sources = replayed_gate_sources(stored)
                if gate_sources:
                    prose_gate_sources[id(prose)] = gate_sources
                groups[-1].append(prose)
    current = next((m for m in reversed(messages) if m.get('role') == 'user'), None)
    current_text = _conversation_user_text(current.get('content', '')) if current else ''
    if current and (not groups or groups[-1][0].get('content') != current_text or len(groups[-1]) > 1):
        groups.append([{'role': 'user', 'content': current.get('content', ''),
                        **_untrusted_user_metadata(current.get('metadata'))}])
    # Preserve a small reference projection before whole-turn trimming can
    # discard a large search result. Never scan older unrelated topics.
    from src.turn_contract import result_reference_followup
    source_context = (recent_source_reference_context(groups[-2])
                      if len(groups) > 1 and result_reference_followup(current_text) else None)
    replaced = []
    # Tool output can dwarf the dialogue (especially a web search). Keep the
    # visible exchange before enforcing the history cap, so one search-heavy
    # turn cannot erase the subject of the next follow-up.
    for index, group in enumerate(groups[:-1]):
        if len(json.dumps(group)) <= 5000 or len(group) < 2:
            continue
        # Keep non-web tool evidence intact: a note/list follow-up may need
        # exact result identifiers, and shortening it would be misleading.
        if not any(
            canonical((call.get('function') or {}).get('name', '')) in {'web_search', 'web_fetch'}
            for message in group if message.get('role') == 'assistant'
            for call in message.get('tool_calls') or ()
        ):
            continue
        answer = next((message.get('content') for message in reversed(group)
                       if message.get('role') == 'assistant'
                       and str(message.get('content') or '').strip()), None)
        if answer is None:
            continue
        answer_text = str(answer)
        if len(answer_text) > 3500:
            answer_text = answer_text[:3500] + '\n[Earlier answer shortened for context.]'
        shortened = {'role': 'assistant', 'content': answer_text}
        # The answer is derived from the untrusted observations removed here, so it
        # keeps their arming. The sources are the server's own derivation over the
        # whole turn (a stored does-not-arm record counts for nothing there), never a
        # stored claim, and they are attached after trimming like any other carry,
        # so the turn stops arming when the window drops it.
        from src.tool_capabilities import without_middle_mentions
        trace = [{**message, 'metadata': {'replayed_gate_sources': prose_gate_sources[id(message)]}}
                 if id(message) in prose_gate_sources else message for message in group]
        carried = without_middle_mentions(
            message['metadata']['source'] for message in replayed_history_gate_messages(trace))
        if carried:
            prose_gate_sources[id(shortened)] = carried if len(carried) <= 8 else ['compacted tool context']
        # Registered messages are keyed by id(), so none may be freed and reused.
        replaced.append(group)
        groups[index] = [group[0], shortened]
    # Drop whole turns only, never orphan tool results from their native calls.
    groups = groups[-8:]
    while len(groups) > 1 and len(json.dumps(groups)) > 22000:
        groups.pop(0)
    # Rehydrate only the most recent referenced image turn. Older images remain
    # readable attachment markers and do not repeatedly consume model context.
    for group in reversed(groups):
        user_message = group[0]
        metadata = user_message.pop('_attachment_metadata', {})
        if (metadata or {}).get('attachments'):
            status = _rehydrate_recent_image(user_message, metadata, owner)
            if isinstance(diagnostics, dict):
                diagnostics['image_rehydration'] = status
            break
    for group in groups:
        group[0].pop('_attachment_metadata', None)
        for message in group:
            # Attached after trimming, so only a retained turn arms the gate and
            # the sizes above are those of the model-visible history. The provider
            # request drops message metadata.
            if id(message) in prose_gate_sources:
                message['metadata'] = {'replayed_gate_sources': prose_gate_sources[id(message)]}
    if source_context:
        groups[-1].insert(0, source_context)
    return saved_context + memory_context + [m for group in groups for m in group]
