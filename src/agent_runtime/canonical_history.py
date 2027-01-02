"""Canonical history validation and nondestructive projection.

Preserves raw conversation history across multi-turn sessions without destructive
mutation. Reuses B7 context contracts while preserving original persisted message
identifiers, source provenance, provider-native tool call relationships, and
owner/project isolation.
"""
from __future__ import annotations

import copy
from typing import Any, Callable, Mapping, Sequence

from src.owner_identity import owner_key, owns_record

from .authority import RequestAuthority
from .canonical_errors import RunValidationError


def _extract_history_messages(history_session: Any) -> list[dict[str, Any]]:
    """Extract raw messages from a history session object."""
    if history_session is None:
        return []
    if hasattr(history_session, "get_context_messages") and callable(history_session.get_context_messages):
        msgs = history_session.get_context_messages()
    elif hasattr(history_session, "history"):
        msgs = history_session.history
    elif hasattr(history_session, "_history"):
        msgs = history_session._history
    elif isinstance(history_session, (list, tuple)):
        msgs = history_session
    else:
        raise RunValidationError(f"Invalid history session object: {type(history_session).__name__} lacks history attribute")

    if msgs is None:
        return []
    if not isinstance(msgs, (list, tuple)):
        raise RunValidationError(f"Invalid history session history: expected sequence, got {type(msgs).__name__}")
    return list(msgs)


def validate_raw_history(
    messages: Sequence[Mapping[str, Any]],
    history_session: Any = None,
    *,
    project_id: str | None = None,
    authority: RequestAuthority | None = None,
    load_persisted: Callable[[], list[dict[str, Any]]] | None = None,
    messages_hold_history: bool = False,
    trimmed_dependencies: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Validate and combine legitimate raw multi-turn conversation history.

    Requirements enforced:
    - Preserves user, assistant, and tool messages intact.
    - Strictly preserves provider-native tool-call and tool-result relationships.
    - Preserves message identifiers and source provenance.
    - Rejects unauthorized owner or project history substitution.
    - Rejects unsupported destructive compaction directives.
    - Rejects malformed or orphaned tool results.

    With ``messages_hold_history`` the caller built *messages* from the session.
    What it left out was trimmed or summarized and must not be added again.
    A caller can collect the source labels of dependent reads for the gate.
    """
    effective_owner = authority.owner if isinstance(authority, RequestAuthority) else None
    effective_session = authority.session_id if isinstance(authority, RequestAuthority) else None
    effective_project = getattr(authority, "project_id", None) if isinstance(authority, RequestAuthority) else None
    # Project scope requires trusted invocation binding and database validation.
    # Client assertions or options cannot substitute for sealed project scope.
    if project_id is not None:
        if not effective_project or project_id != effective_project:
            raise RunValidationError("History project scope has no trusted invocation binding")
    if history_session is not None:
        session_owner = getattr(history_session, "owner", None) or getattr(history_session, "user_id", None)
        if session_owner is not None and (
            not isinstance(session_owner, str) or not effective_owner
            or not owns_record(effective_owner, owner_key(session_owner))
        ):
            raise RunValidationError("History session owner mismatch or missing caller authority")
        session_id = getattr(history_session, "id", None) or getattr(history_session, "session_id", None)
        if not effective_session or session_id != effective_session:
            raise RunValidationError("History session identity mismatch or missing caller authority")
        sess_project = getattr(history_session, "project_id", None)
        if sess_project is not None:
            if not effective_project or sess_project != effective_project:
                raise RunValidationError("History project scope has no trusted invocation binding")

    def persisted_id(message):
        metadata = message.get("metadata") if isinstance(message, Mapping) else None
        return metadata.get("_db_id") if isinstance(metadata, Mapping) else None

    persisted = None
    if load_persisted is not None and (history_session is not None or any(persisted_id(m) is not None for m in messages)):
        persisted = load_persisted()
    session_messages = []
    if history_session is not None:
        session_messages = persisted if persisted is not None else _extract_history_messages(history_session)

    # 2. Rejection of destructive compaction modes
    for msg in (*session_messages, *messages):
        if not isinstance(msg, Mapping):
            raise RunValidationError(f"Malformed message in history: expected dict, got {type(msg).__name__}")
        if msg.get("role") not in ("system", "user", "assistant", "tool"):
            raise RunValidationError("History requires chat messages with a valid role")
        metadata = msg.get("metadata") or {}
        if not isinstance(metadata, Mapping):
            raise RunValidationError("Malformed message metadata in conversation history")
        if msg.get("compaction_mode") == "destructive" or metadata.get("destructive_compaction"):
            raise RunValidationError("Unsupported destructive compaction mode in conversation history")
        for fields in (msg, metadata):
            msg_owner = fields.get("owner")
            if msg_owner is not None and (
                not isinstance(msg_owner, str) or not effective_owner
                or not owns_record(effective_owner, owner_key(msg_owner))
            ):
                raise RunValidationError("Message owner mismatch or missing caller authority")
            if fields.get("session_id") is not None and (
                not effective_session or fields["session_id"] != effective_session
            ):
                raise RunValidationError("Message session identity mismatch or missing caller authority")
            msg_project = fields.get("project_id")
            if msg_project is not None:
                if not effective_project or msg_project != effective_project:
                    raise RunValidationError("History project scope has no trusted invocation binding")

    # 3. Assemble combined history without mutating raw inputs
    incoming = [dict(m) for m in messages]
    if persisted is not None:
        by_id = {persisted_id(record): record for record in persisted if persisted_id(record)}
        for index, message in enumerate(incoming):
            message_id = persisted_id(message)
            if message_id is None:
                continue
            current = by_id.get(message_id) if isinstance(message_id, str) else None
            if current is None or (current["role"], current["content"]) != (message["role"], message.get("content")):
                raise RunValidationError("Claimed persisted history differs from the current session")
            incoming[index] = current
    def _transcript_key(msg: Mapping[str, Any]) -> tuple[Any, ...]:
        return (
            msg.get("role"),
            msg.get("content"),
            msg.get("tool_calls"),
            msg.get("tool_call_id"),
        )

    combined = [dict(m) for m in session_messages]
    incoming_keys = [_transcript_key(m) for m in incoming]

    def replace_incoming_history(authoritative):
        keys = [_transcript_key(m) for m in authoritative]
        for index in range(len(incoming_keys) - len(keys) + 1):
            if incoming_keys[index:index + len(keys)] == keys:
                return incoming[:index] + authoritative + incoming[index + len(keys):]
        return None

    matched = replace_incoming_history(combined) if combined else None
    if matched is None and combined:
        # Chat ingress may already have expanded stored tool events. Derive
        # the same projection from the bound history before accepting it.
        from src.tool_history import project_tool_history

        projected = project_tool_history(combined)
        matched = replace_incoming_history(projected)
        if matched is None and messages_hold_history and trimmed_dependencies is not None:
            from src.tool_capabilities import dependent_private_sources

            trimmed_dependencies.update(dependent_private_sources(retained_history_provenance(projected)))
    if matched is not None:
        # HTTP ingress can already include the session's complete transcript
        # (potentially with stripped/normalized metadata). Preserve authoritative
        # session_messages for the matched span without duplicating history.
        combined = matched
    elif messages_hold_history:
        combined = incoming
    elif combined and incoming and combined[-1].get("role") == "user" and incoming[0].get("role") == "user" and (
        (
            persisted_id(combined[-1]) is not None
            and persisted_id(combined[-1]) == persisted_id(incoming[0])
        ) or (
            (persisted_id(combined[-1]) is None or persisted_id(incoming[0]) is None)
            and (combined[-1].get("content"), combined[-1].get("id"))
            == (incoming[0].get("content"), incoming[0].get("id"))
        )
    ):
        combined.extend(incoming[1:])
    else:
        combined.extend(incoming)

    if not combined:
        raise RunValidationError("Conversation history cannot be empty")

    # 4. Role and Sequence Integrity
    first_non_system = next((m for m in combined if m.get("role") != "system"), None)
    if first_non_system is None:
        raise RunValidationError("Conversation history must contain at least one non-system message")
    if first_non_system.get("role") in {"assistant", "tool"}:
        raise RunValidationError(
            f"Invalid conversation history: conversation cannot begin with {first_non_system.get('role')} message"
        )

    # 5. Tool Call & Tool Result Pair Integrity
    seen_call_ids: set[str] = set()
    idx = 0
    n = len(combined)
    while idx < n:
        msg = combined[idx]
        role = msg.get("role")
        tool_calls = msg.get("tool_calls")

        if role == "tool":
            # Orphaned tool message: must be preceded by an assistant message with matching tool_calls
            raise RunValidationError("Orphaned tool result without preceding assistant tool call in history")

        if role == "assistant" and tool_calls is not None:
            if not isinstance(tool_calls, list) or not tool_calls:
                raise RunValidationError("Assistant message with tool_calls must have a non-empty list of tool calls")

            call_ids: list[str] = []
            for tc in tool_calls:
                if not isinstance(tc, Mapping):
                    raise RunValidationError("Malformed tool call in assistant message: expected mapping")
                cid = tc.get("id")
                if not isinstance(cid, str) or not cid.strip():
                    raise RunValidationError("Tool call missing valid 'id' in assistant message")
                if cid in seen_call_ids or cid in call_ids:
                    raise RunValidationError("Duplicate tool call id in conversation history")
                fn = tc.get("function")
                if not isinstance(fn, Mapping) or not fn.get("name"):
                    raise RunValidationError("Tool call missing valid function structure")
                call_ids.append(cid)
                seen_call_ids.add(cid)

            # Look ahead for matching tool messages
            expected_ids = set(call_ids)
            tool_idx = idx + 1
            answered_ids: set[str] = set()

            while tool_idx < n and combined[tool_idx].get("role") == "tool":
                t_msg = combined[tool_idx]
                t_id = t_msg.get("tool_call_id")
                if not t_id or not isinstance(t_id, str):
                    raise RunValidationError("Tool result message missing valid 'tool_call_id'")
                if t_id not in expected_ids:
                    raise RunValidationError(
                        "Unexpected tool_call_id not matching current assistant tool batch"
                    )
                if t_id in answered_ids:
                    raise RunValidationError("Duplicate tool result for tool_call_id in history")
                answered_ids.add(t_id)
                tool_idx += 1

            if answered_ids != expected_ids:
                raise RunValidationError(
                    "Missing tool results for assistant tool calls in history"
                )

            # Fast-forward index to the end of the tool results
            idx = tool_idx
            continue

        idx += 1

    return copy.deepcopy(combined)


def nondestructive_context_projection(
    messages: Sequence[Mapping[str, Any]],
    *,
    context_budget: int | None = None,
    max_tokens: int | None = 4096,
) -> list[dict[str, Any]]:
    """Project raw messages for provider context non-destructively.

    Does not mutate input messages or nested metadata dicts.
    Preserves message identifiers and source provenance.
    Applies whole-exchange context trimming when context_budget is exceeded.
    """
    from src.context_compactor import trim_for_context
    from src.generation_budget import answer_reserve

    # Deepcopy to ensure full detachment from raw durable structures
    projected = copy.deepcopy(list(messages))

    if context_budget and context_budget > 0:
        projected = trim_for_context(
            projected,
            int(context_budget),
            reserve_tokens=answer_reserve(context_budget, max_tokens),
        )

    return projected



def retained_history_provenance(messages: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """One chronological gate input, including original attachment and origin metadata."""
    from backend.agent.compact_history import replayed_history_gate_messages
    from src.tool_capabilities import gate_sources
    from src.tool_history import context_carriers, is_projected_tool_history, replayed_gate_carriers

    ordered = []
    projected = []
    turn = 0  # where the tool results projected for the next answer begin
    calls = None
    for message in messages:
        role = message.get("role")
        metadata = message.get("metadata")
        if not isinstance(metadata, dict):
            metadata = {}
        # A primary turn can arrive as stored events alone, or with the
        # corresponding projection immediately before its retained prose.
        if role == "assistant":
            calls = message if message.get("tool_calls") else None
            recorded = replayed_gate_carriers(message)
            sources = [source for carrier in recorded for source in gate_sources(carrier["metadata"])]
            if sources and projected[-len(sources):] != sources:
                ordered.extend(recorded)
            ordered[turn:turn] = context_carriers(message)
            if metadata.get("replayed_gate_sources"):
                ordered.extend(replayed_history_gate_messages([message]))
        if role == "tool":
            # Re-derive unsigned native results even when metadata claims
            # they do not arm. Keep a signed observation on its own message.
            group = [calls, message] if calls else [message]
            for carrier in replayed_history_gate_messages(group):
                if (metadata.get("trusted") is not False or metadata.get("tool_gate_untrusted") is not True
                        or carrier["metadata"]["source"] not in gate_sources(metadata)):
                    ordered.append(carrier)
        ordered.append(message)
        if is_projected_tool_history(message) or metadata.get("source") == "prior tool results":
            if metadata.get("trusted") is False and metadata.get("tool_gate_untrusted") is True:
                projected.extend(gate_sources(metadata))
        else:
            projected.clear()
            turn = len(ordered)
    return ordered


def gate_timeline(raw_history: Sequence[Mapping[str, Any]],
                  ingress: Sequence[Mapping[str, Any]] = ()) -> list[dict[str, Any]]:
    """The gate input of the whole conversation, also of what trimming leaves out of the request.

    Whether private data was read after outside text depends on the order, so
    each message is observed once and in its place. ``validate_raw_history``
    ends with the messages of *ingress*, one for one, and can put the stored
    copy of a message in place of the one that was sent. If their metadata
    differs, both copies count.
    """
    first = len(raw_history) - len(ingress)
    if first < 0:
        raise RunValidationError("Conversation history lost messages of the request")
    sent = {id(raw_history[first + index]): message for index, message in enumerate(ingress)}
    timeline = []
    for entry in retained_history_provenance(raw_history):
        copy_sent = sent.get(id(entry))
        if copy_sent is not None and (copy_sent.get("metadata") or {}) != (entry.get("metadata") or {}):
            timeline.append(copy_sent)
        timeline.append(entry)
    return timeline
