"""Route request preparation that does not depend on loop state.

`trim_route_request_messages` applies one candidate route's own context budget
to the messages it will be sent. It used to be a closure inside
`stream_agent_loop`; everything it read from the enclosing scope is now an
explicit argument.

Collaborators (`get_setting`, `estimate_tokens`, `message_text`) are passed in
by the caller instead of imported here. `stream_agent_loop` hands over its own
module-level names, so the behavior (and the long-standing practice of tests
patching those names on `src.agent_loop`) is unchanged, and this module does
not import the agent loop.

The only side effect is recording the resolved context window for the
(url, model) pair in `route_context_lengths`, which the caller owns.
"""
from __future__ import annotations

import logging
import os
import re
from collections.abc import Callable, Mapping, MutableMapping, Sequence
from typing import Any, Optional, List, Dict

from src.agent_runtime.canonical_errors import RunValidationError
from src.owner_identity import owns_record
from src.prompt_security import untrusted_context_message

logger = logging.getLogger(__name__)


def message_content_text(message: Mapping[str, Any]) -> str:
    content = (message or {}).get("content", "")
    if isinstance(content, list):
        return " ".join(
            str(block.get("text") or "")
            for block in content
            if isinstance(block, dict)
        )
    return str(content or "")


def _without_protection(items: Sequence[Mapping[str, Any]]) -> list[dict]:
    # Route markers remain internal for later prompt rebuilding;
    # protection metadata is only needed during trimming.
    return [{k: v for k, v in message.items() if k != "_protected"} for message in items]


def is_direct_conversation_message(message: Any) -> bool:
    """True for a real user or assistant turn.

    Injected scaffolding and untrusted external text (a message flagged
    `trusted: False` with a source) are not conversation, so they never count
    toward reconciling the caller's messages with the session history. An
    assistant message that only carries tool calls is a replayed tool exchange,
    not a turn of the conversation.
    """
    if not isinstance(message, dict) or message.get("role") not in {"user", "assistant"}:
        return False
    if message.get("_agent_injected") or message.get("tool_calls"):
        return False
    metadata = message.get("metadata") or {}
    return not (metadata.get("trusted") is False and metadata.get("source"))


def runtime_candidate(candidate: tuple) -> tuple:
    """Rewrite a candidate's URL for the native runtime (docker host names).

    A failure to rewrite leaves the candidate exactly as given.
    """
    candidate_url, candidate_model, candidate_headers = candidate
    try:
        from src.endpoint_resolver import _rewrite_docker_host_for_native_runtime

        candidate_url = _rewrite_docker_host_for_native_runtime(candidate_url)
    except Exception:
        pass
    return candidate_url, candidate_model, candidate_headers


def trim_route_request_messages(
    candidate_url: str,
    candidate_model: str,
    route_messages: Sequence[dict],
    *,
    last_user: str,
    context_length: int,
    max_tokens: int | None,
    client_runtime_context: Mapping[str, Any] | None,
    route_context_lengths: MutableMapping[tuple[str, str], int],
    get_setting: Callable[..., Any],
    estimate_tokens: Callable[[Sequence[dict]], int],
    message_text: Callable[[dict], str],
    tool_schema_tokens: int = 0,
) -> list[dict]:
    """Apply the candidate route's own context budget to its request."""
    try:
        from src.context_compactor import trim_for_context
        from src.context_budget import (
            compute_trim_context_window,
            compute_input_token_budget,
            DEFAULT_BUDGET,
            DEFAULT_HARD_MAX,
            budget_is_explicit as _budget_is_explicit,
        )
        from src.model_context import budget_context_for_model

        candidate_context = budget_context_for_model(
            candidate_url,
            candidate_model,
            fallback=context_length,
        )
        # A proxy can serve a model under a familiar family name while
        # enforcing a smaller context window than the family default.
        # Native clients that know that transport limit may pass it in the
        # runtime context; never budget above the tighter endpoint limit.
        try:
            runtime_context_window = int(
                (client_runtime_context or {}).get("model_context_window") or 0
            )
        except (AttributeError, TypeError, ValueError):
            runtime_context_window = 0
        if runtime_context_window > 0:
            candidate_context = (
                min(candidate_context, runtime_context_window)
                if candidate_context > 0
                else runtime_context_window
            )
        route_context_lengths[(candidate_url, candidate_model)] = candidate_context
        soft_budget = int(get_setting("agent_input_token_budget", DEFAULT_BUDGET) or 0)
        if soft_budget <= 0:
            return _without_protection(route_messages)
        before_trim_tokens = estimate_tokens(route_messages)
        reserve_tokens = min(max(max_tokens or 1024, 512), 2048)
        try:
            hard_max = int(
                get_setting("agent_input_token_hard_max", DEFAULT_HARD_MAX)
                or DEFAULT_HARD_MAX
            )
        except (TypeError, ValueError):
            hard_max = DEFAULT_HARD_MAX
        if hard_max <= 0:
            hard_max = DEFAULT_HARD_MAX
        budget_is_explicit = _budget_is_explicit(soft_budget)
        effective_budget = compute_input_token_budget(
            soft_budget,
            candidate_context,
            budget_is_explicit,
            hard_max=hard_max,
        )
        if 0 < candidate_context <= 8192:
            # Small local servers often tokenize chat wrappers and tool
            # results much more generously than our rough estimator. Keep
            # substantial headroom for those wrappers and generation so a
            # follow-up tool round cannot exceed the server's n_ctx.
            # 0 means the window is unknown, which already gets the
            # conservative default budget; clamping it as well cut every
            # request to 1200 tokens and dropped open documents (#6678).
            from src.generation_budget import context_safety_margin, estimate_multimodal_image_tokens

            conservative = max(1200, int(candidate_context * 0.40))
            # Do not discard a complete, affordable tool exchange merely
            # because its schemas consumed the small-window heuristic. Keep
            # the full response allowance and the provider safety margin.
            if (not budget_is_explicit and max_tokens and max_tokens > 0
                    and any(m.get("role") == "tool" for m in route_messages)):
                available = (candidate_context - max_tokens - context_safety_margin(candidate_context)
                             - estimate_multimodal_image_tokens(route_messages))
                if before_trim_tokens + tool_schema_tokens <= available:
                    conservative = max(conservative, available)
            effective_budget = min(effective_budget, conservative)
            reserve_tokens = max(reserve_tokens, 1024)
        # Native schemas share the provider context with messages. Reserve
        # their measured estimate before trimming optional conversation history.
        schema_reserve = max(0, int(tool_schema_tokens))
        effective_budget = max(1, effective_budget - schema_reserve)
        message_context = max(1, candidate_context - schema_reserve) if candidate_context > 0 else 0
        trim_window, reserve_tokens = compute_trim_context_window(
            effective_budget,
            message_context,
            reserve_tokens,
        )
        # The compactor copies messages when shortening them. Track the
        # actual direct turn across copies, even if an older turn has identical
        # text. Replace a clipped copy in place before native tool results.
        projection = list(route_messages)
        marker = object()
        direct = None
        for index in range(len(projection) - 1, -1, -1):
            message = projection[index]
            if message.get("role") == "user" and is_direct_conversation_message(message):
                if last_user.strip() and message_text(message).strip() == last_user.strip():
                    direct = message
                    projection[index] = {**message, "_route_turn": marker}
                break
        trimmed_messages = trim_for_context(
            projection,
            trim_window,
            reserve_tokens=reserve_tokens,
        )
        if direct is not None:
            trimmed_messages = [
                direct if m.get("_route_turn") is marker else m for m in trimmed_messages
            ]
        # Final provider-boundary invariant: context trimming is allowed
        # to discard optional history and injected evidence, never the
        # direct request that defines the turn.  Keep this check after
        # trim_for_context because the latter may classify a role=user
        # runtime envelope as the newest turn in a malformed/legacy route.
        _trimmed_direct_user_texts = {
            message_text(message).strip()
            for message in trimmed_messages
            if (
                isinstance(message, dict)
                and message.get("role") == "user"
                and not (
                    (message.get("metadata") or {}).get("trusted") is False
                    and (message.get("metadata") or {}).get("source")
                )
                and not message.get("_agent_injected")
            )
        }
        if last_user.strip() and last_user.strip() not in _trimmed_direct_user_texts:
            logger.warning(
                "[agent-context] final trimmed request lost direct user turn; restoring it before provider call"
            )
            _trimmed_visual_evidence = [
                message
                for message in trimmed_messages
                if (
                    isinstance(message, dict)
                    and message.get("role") == "user"
                    and (message.get("metadata") or {}).get("source")
                    == "tool visual evidence"
                )
            ]
            trimmed_messages = [
                message for message in trimmed_messages
                if not (
                    isinstance(message, dict)
                    and message.get("role") == "user"
                    and (message.get("metadata") or {}).get("trusted") is False
                    and (message.get("metadata") or {}).get("source")
                )
            ] + [
                {"role": "user", "content": last_user},
                # Keep the newest tool pixels after the restored task
                # text. Provider sanitization merges these consecutive
                # user turns into one final multimodal turn; hosted
                # vision APIs may ignore images stranded in an older turn.
                *_trimmed_visual_evidence,
            ]
        after_trim_tokens = estimate_tokens(trimmed_messages)
        if after_trim_tokens < before_trim_tokens:
            logger.info(
                "[agent] soft-trimmed route model=%s context: %s -> %s tokens "
                "(budget=%s, reserve=%s)",
                candidate_model,
                before_trim_tokens,
                after_trim_tokens,
                trim_window,
                reserve_tokens,
            )
        return _without_protection(trimmed_messages)
    except Exception as e:
        logger.warning(
            "[agent] Soft context trim skipped for route model=%s: %s",
            candidate_model,
            e,
        )
        return _without_protection(route_messages)


def uploaded_files_context_message(uploaded_files: Optional[List[Dict]]) -> Optional[Dict]:
    if not uploaded_files:
        return None

    lines = [
        "Uploaded files attached to the latest user turn:",
    ]
    for item in uploaded_files[:20]:
        name = str(item.get("name") or item.get("id") or "upload")
        bits = [
            f"id={item.get('id', '')}",
            f"name={name}",
        ]
        if item.get("mime"):
            bits.append(f"mime={item.get('mime')}")
        if item.get("size") is not None:
            bits.append(f"size={item.get('size')} bytes")
        if item.get("path"):
            bits.append(f"path={item.get('path')}")
        lines.append("- " + "; ".join(bits))
    if len(uploaded_files) > 20:
        lines.append(f"- ... {len(uploaded_files) - 20} more upload(s) omitted from this manifest")
    lines.extend([
        "",
        "For a readable non-image attachment, call `read_file` on its listed path before answering. "
        "`read_file` automatically extracts TXT, PDF, DOC/DOCX, PPTX, XLS/XLSX, and EPUB content. "
        "Do not use bash, cat, grep, unzip, or ad-hoc Python to read an uploaded document. "
        "Do not say uploaded files are undiscoverable when they are listed here.",
    ])
    return untrusted_context_message(
        "current chat uploaded files",
        "\n".join(lines),
    )


def inline_uploaded_files_context(items, *, owner, readable_ids=frozenset()):
    """Describe owner-checked attachments and the exact available read references."""
    from src.tool_utils import get_upload_handler

    if not owner or not isinstance(items, (list, tuple)):
        raise RunValidationError('Uploaded context requires an owner-scoped manifest')
    handler = get_upload_handler()
    if handler is None:
        raise RunValidationError('Uploaded context requires the owner-scoped upload store')
    lines = ['Files attached to the latest user turn:']
    for item in items[:20]:
        attachment_id = item.get('id') if isinstance(item, dict) else None
        if not isinstance(attachment_id, str) or not attachment_id:
            raise RunValidationError('Uploaded context requires an attachment identity')
        info = handler.resolve_upload(attachment_id, owner=owner, allow_admin=False)
        if not isinstance(info, dict) or info.get('id') != attachment_id or not owns_record(owner, info.get('owner')):
            raise RunValidationError('Uploaded context is outside the invocation owner scope')
        name = info.get('name') or info.get('original_name') or attachment_id
        reference = f" odysseus://attachment/{attachment_id}" if attachment_id in readable_ids else ""
        lines.append(f"- {name} ({info.get('mime') or 'unknown type'}){reference}")
    if readable_ids:
        lines.append("Use read_file with the exact listed attachment reference for a file you need to read.")
    else:
        lines.append('Use the attachment content already supplied in the conversation. '
                     'The file list by itself does not provide file contents or tool access.')
    return untrusted_context_message('current chat uploaded files', '\n'.join(lines))



_READABLE_UPLOAD_SUFFIXES = frozenset({
    ".txt", ".md", ".markdown", ".csv", ".json", ".log", ".xml", ".html",
    ".htm", ".py", ".js", ".ts", ".tsx", ".jsx", ".css", ".sql", ".yaml",
    ".yml", ".doc", ".docx", ".pdf", ".pptx", ".xls", ".xlsx", ".epub",
})
_UPLOAD_MUTATION_REQUEST_RE = re.compile(
    r"\b(?:edit|modify|change|update|rewrite|replace|remove|delete|add|append|"
    r"insert|convert|fill|sign|annotate|export|save|create|write)\b",
    re.IGNORECASE,
)
_UPLOAD_READ_OPTOUT_RE = re.compile(
    r"\b(?:ignore|skip)\s+(?:(?:this|the|that)\s*)?(?:attachment|upload|file|document)\b|"
    r"\b(?:do\s+not|don't|dont|without)\s+(?:open(?:ing)?|read(?:ing)?|inspect(?:ing)?)\b",
    re.IGNORECASE,
)


def uploaded_file_read_only_turn(
    uploaded_files: Optional[List[Dict]],
    text: str,
) -> bool:
    """Route readable current-turn uploads through the document reader.

    TUI workspace routing normally prefers host_shell because local project
    files live on the TUI machine. Chat uploads are different: they have
    already been copied to the owner-scoped server upload directory, where the
    backend read_file tool can safely open and extract them.
    """
    request_text = str(text or "")
    if not uploaded_files or _UPLOAD_MUTATION_REQUEST_RE.search(request_text):
        return False
    if _UPLOAD_READ_OPTOUT_RE.search(request_text):
        return False
    return any(_readable_upload(item) for item in uploaded_files)


def _readable_upload(item):
    if not isinstance(item, dict) or not item.get("path"):
        return False
    mime = str(item.get("mime") or "").lower()
    if mime.startswith(("image/", "audio/", "video/")):
        return False
    name = str(item.get("name") or item.get("path") or "")
    return os.path.splitext(name)[1].lower() in _READABLE_UPLOAD_SUFFIXES


def bind_current_upload_reads(authority, items, request_text):
    """Grant only the readable IDs submitted on this authenticated user turn."""
    from dataclasses import replace
    import json

    from .authority import ExactOperation, OperationGrant
    from .owned_resources import _attachment, attachment_selector
    from .resources import NativeBackendResource, OwnedScope

    if (authority.inherited or not authority.owner or not authority.session_id
            or not uploaded_file_read_only_turn(items, request_text)):
        return authority, frozenset()
    inputs = set()
    identifiers = set()
    for item in items[:20]:
        if not _readable_upload(item) or not isinstance(item.get("id"), str):
            continue
        operation = ExactOperation.normalize("read_file", json.dumps({
            "path": "odysseus://attachment/" + item["id"],
        }))
        if authority.restricted(operation):
            continue
        try:
            identifier = attachment_selector(operation)
            _attachment(identifier, authority.owner, authority.session_id)
        except (ValueError, OSError):
            continue
        identifiers.add(identifier)
        inputs.add(operation.input)
    if not identifiers:
        return authority, frozenset()

    grant = next((grant for grant in authority.grants if grant.tool == "read_file"), None)
    if grant is not None and grant.inputs is not None:
        grant = replace(grant, inputs=grant.inputs | inputs)
    elif grant is None:
        grant = OperationGrant("read_file", inputs=frozenset(inputs))
    grants = tuple(existing for existing in authority.grants if existing.tool != "read_file") + (grant,)
    backend = NativeBackendResource("read_file")
    scope = OwnedScope("attachments", authority.owner, authority.session_id, frozenset(identifiers))
    return replace(authority, grants=grants,
                   backend_resources=tuple(dict.fromkeys((*authority.backend_resources, backend))),
                   owned_scopes=(*authority.owned_scopes, scope)), scope.record_ids
