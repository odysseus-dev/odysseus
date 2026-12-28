"""An agent answer that was stopped before the completion check ran.

The chat shows its draft again after a reload. In the history that models read,
a notice stands in its place, because nobody checked what the draft claims. Only
the request that resumes the answer also gets the draft, labelled as unchecked.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from src.text_helpers import strip_think

NOTICE = "[Agent interrupted before verification. Check any actions before retrying.]"
# Message metadata, written by the server only (see sanitize_client_message_metadata).
DRAFT_KEY = "stopped_draft"
RESUME_LABEL = (
    "[Unchecked draft of this answer, given only to continue it after its last words. "
    "It is no evidence that an action happened.]"
)


def _field(message: Any, name: str) -> Any:
    return message.get(name) if isinstance(message, Mapping) else getattr(message, name, None)


def _metadata(message: Any) -> Mapping[str, Any]:
    metadata = _field(message, "metadata")
    return metadata if isinstance(metadata, Mapping) else {}


def asks_to_resume(message: Any) -> bool:
    """Whether this is the message that the Resume button sends."""
    normalized = " ".join(str(_field(message, "content") or "").strip().lower().split())
    return _field(message, "role") == "user" and (
        "previous response was interrupted" in normalized
        or normalized in {"continue from where you left off.", "continue from where you left off"}
    )


def is_cancelled_placeholder(message: Any) -> bool:
    """The empty message that the page saves when it saw no text before Stop."""
    return (_field(message, "role") == "assistant" and not _field(message, "content")
            and _metadata(message).get("cancelled") is True)


def is_stopped_record(message: Any) -> bool:
    """The server's own record of a stopped agent answer."""
    return _field(message, "role") == "assistant" and _metadata(message).get("unverified") is True


def shown_content(content: Any, metadata: Any) -> Any:
    """The text of a message as the user saw it, for the chat and its exports."""
    draft = metadata.get(DRAFT_KEY) if isinstance(metadata, Mapping) else None
    return content.replace(NOTICE, draft, 1) if draft and isinstance(content, str) else content


def shown_messages(history: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Copies for the chat, with the draft of a stopped answer in its place."""
    return [
        {**entry, "content": shown_content(entry.get("content"), entry["metadata"]),
         "metadata": {key: value for key, value in entry["metadata"].items() if key != DRAFT_KEY}}
        if DRAFT_KEY in (entry.get("metadata") or {}) else entry
        for entry in history
    ]


def after_rewrite(content: Any, metadata: Any, text: str) -> tuple[str, Any]:
    """The content and the metadata to store when a model rewrote an answer.

    Nobody checked the new wording of a draft either. It takes the place of the
    draft, and models keep reading the notice.
    """
    if (isinstance(content, str) and NOTICE in content and isinstance(metadata, Mapping)
            and (DRAFT_KEY in metadata or metadata.get("unverified") is True)):
        return NOTICE, {**metadata, DRAFT_KEY: text}
    return text, metadata


def without_draft(message: dict[str, Any]) -> dict[str, Any]:
    """The message for a model. The stored one is not changed."""
    if DRAFT_KEY not in (message.get("metadata") or {}):
        return message
    return {**message, "metadata": {key: value for key, value in message["metadata"].items() if key != DRAFT_KEY}}


def with_resumed_draft(messages: list[Any], history: Sequence[Any]) -> list[Any]:
    """Give the model the draft that the newest message asks it to continue.

    *messages* carry the position of their stored message in ``_history_coord``.
    An answer that was stopped again after a Resume brings all of its parts.
    """
    drafts: dict[int, str] = {}
    index = len(history) - 1
    while index > 0 and asks_to_resume(history[index]):
        metadata = _metadata(history[index - 1])
        draft = strip_think(str(metadata.get(DRAFT_KEY) or ""), prompt_echo=False).strip()
        if not draft or metadata.get("stopped") is not True:
            break
        drafts[index - 1] = draft
        index -= 2
    if not drafts:
        return messages
    return [
        {**message, "content": f"{message['content']}\n\n{RESUME_LABEL}\n{drafts[message['_history_coord']]}"}
        if isinstance(message, dict) and message.get("role") == "assistant"
        and message.get("_history_coord") in drafts else message
        for message in messages
    ]
