"""Shared owner identity constants and helpers."""

from __future__ import annotations

import os
from typing import Optional


DEFAULT_LOCAL_OWNER = "__odysseus_local__"
DEFAULT_LOCAL_OWNER_LABEL = "Local"
INTERNAL_TOOL_USER = "internal-tool"

REQUEST_SENTINEL_OWNERS = frozenset({INTERNAL_TOOL_USER, "api", "demo", "system"})
RESERVED_AUTH_USERNAMES = REQUEST_SENTINEL_OWNERS | {DEFAULT_LOCAL_OWNER}


def auth_disabled() -> bool:
    """Return True only when auth is explicitly disabled by configuration."""
    return os.getenv("AUTH_ENABLED", "true").strip().lower() == "false"


def normalize_owner(owner: str | None) -> Optional[str]:
    """Normalize an owner-like value without inventing a fallback identity."""
    value = str(owner or "").strip()
    return value or None


def owner_key(owner: str | None) -> Optional[str]:
    normalized = normalize_owner(owner)
    return normalized.lower() if normalized else None


def is_request_sentinel_owner(owner: str | None) -> bool:
    return owner_key(owner) in REQUEST_SENTINEL_OWNERS


def matches_chat_origin_owner(chat_owner: str | None, owner: str) -> bool:
    """Match a chat to the owner returned by require_user() or stored on a job.

    Only explicit no-login mode pairs an empty request owner with a legacy
    chat. The reserved local storage owner still requires an exact match.
    """
    if owner == "":
        return auth_disabled() and chat_owner in (None, "")
    return bool(owner) and chat_owner == owner and not is_request_sentinel_owner(owner)


def effective_storage_owner(owner: str | None, *, auth_is_disabled: bool | None = None) -> Optional[str]:
    """Resolve the owner used for storage writes that need a real bucket.

    ``None`` still means no authenticated owner when auth is enabled. In the
    explicit no-login mode, it resolves to the reserved local owner instead of
    conflating local-operator writes with legacy NULL/ownerless rows.
    """
    normalized = normalize_owner(owner)
    if normalized:
        if is_request_sentinel_owner(normalized):
            return None
        return normalized
    disabled = auth_disabled() if auth_is_disabled is None else auth_is_disabled
    if disabled:
        return DEFAULT_LOCAL_OWNER
    return None


def is_default_local_owner(owner: str | None) -> bool:
    return owner_key(owner) == DEFAULT_LOCAL_OWNER


def acting_owner(owner: str | None) -> str:
    """The identity an agent turn acts as, or "" when it has none.

    With sign-in switched off nobody is signed in, and the turn acts as the
    local operator. With sign-in on, a missing user stays missing, so every
    check that needs an owner still refuses it.
    """
    return owner_key(owner) or (DEFAULT_LOCAL_OWNER if auth_disabled() else "")


def is_local_operator(owner: str | None) -> bool:
    """Whether ``owner`` is the operator of an install without sign-in.

    Like the panels in that mode, the operator reaches every record, whichever
    account it is stored under. The name alone gives nothing while sign-in is on.
    """
    return is_default_local_owner(owner) and auth_disabled()


def owns_record(owner: str | None, record_owner: str | None) -> bool:
    """Whether an agent acting as ``owner`` may use a record of ``record_owner``."""
    return is_local_operator(owner) or record_owner == owner


def record_owner_for(owner: str | None) -> Optional[str]:
    """The owner to filter and save records with for an agent acting as ``owner``.

    None for the local operator: no filter, and new records are saved the way
    the panels save them, so the startup sweep can give them to an account.
    """
    return None if is_local_operator(owner) else owner
