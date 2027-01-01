"""Shared model eligibility policy (allowed_models / block_all_models).

Centralizes per-user model restriction checks across chat, compare, research,
scheduled tasks, and model-interaction agent tools so every model-invoking
surface enforces identical normalized rules.
"""

from __future__ import annotations

from typing import Optional

from fastapi import HTTPException

from src.owner_identity import auth_disabled, is_request_sentinel_owner


def normalize_model_id(model: str | None) -> str:
    """Normalize a model identifier for case- and whitespace-insensitive comparison."""
    return str(model or "").strip().casefold()


def allowed_models_from_privileges(privs: dict | None) -> Optional[frozenset[str]]:
    """Return normalized set of allowed model IDs, ``frozenset()`` when all
    models are blocked, or ``None`` when unrestricted."""
    if not isinstance(privs, dict):
        return None
    if privs.get("block_all_models"):
        return frozenset()
    allowed_raw = privs.get("allowed_models")
    allowed = allowed_raw if isinstance(allowed_raw, list) else []
    normalized = frozenset(
        normalize_model_id(m) for m in allowed if isinstance(m, str) and m.strip()
    )
    restricted = bool(privs.get("allowed_models_restricted")) or bool(normalized)
    return normalized if restricted else None


def allowed_models_for_owner(
    owner: str | None,
    *,
    auth_manager=None,
) -> Optional[frozenset[str]]:
    """Resolve the normalized model allowlist for *owner*, or ``None`` when unrestricted."""
    owner_norm = str(owner or "").strip().lower()
    if not owner_norm or is_request_sentinel_owner(owner_norm) or auth_disabled():
        return None
    mgr = auth_manager
    if mgr is None:
        try:
            from core.auth import get_auth_manager
            mgr = get_auth_manager()
        except Exception:
            return frozenset()
    if mgr is None:
        return None
    if not getattr(mgr, "is_configured", True):
        return None
    try:
        privs = mgr.get_privileges(owner_norm) or {}
    except Exception:
        return frozenset()
    return allowed_models_from_privileges(privs)


def is_model_allowed(
    model: str | None,
    allowed_models: Optional[frozenset[str]],
) -> bool:
    """Return True if *model* is permitted under *allowed_models*."""
    if allowed_models is None:
        return True
    if not allowed_models:
        return False
    norm = normalize_model_id(model)
    if not norm:
        return False
    return norm in allowed_models


def require_model_allowed_for_owner(
    owner: str | None,
    model: str | None,
    *,
    auth_manager=None,
) -> None:
    """Raise HTTP 403 if *owner* is not allowed to invoke *model*."""
    allowed = allowed_models_for_owner(owner, auth_manager=auth_manager)
    if allowed is None:
        return
    if not is_model_allowed(model, allowed):
        raise HTTPException(
            403,
            f"Your account is not allowed to use model '{model or ''}'.",
        )
