"""Pure configuration helpers for model tool-surface selection.

Provides endpoint lookup key resolution, tool mode parsing, per-model mode
matching, and configured model tool-surface discovery without depending on
agent coordinator runtime state.
"""
from __future__ import annotations

import json
import logging
import os
import re
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_MODEL_TOOL_SURFACES = {"none", "compact", "full", "spec"}


def _normalize_model_tool_surface(value: Any) -> str:
    value = str(value or "").strip().lower()
    return value if value in _MODEL_TOOL_SURFACES else ""


def _model_id_tokens(value: Any) -> List[str]:
    leaf = os.path.basename(str(value or "").strip().rstrip("/")).lower()
    return [part for part in re.split(r"[^a-z0-9]+", leaf) if part]


def _model_tool_mode_for_model(modes: Dict[str, str], model: str) -> str:
    """Resolve a per-model tool mode across exact ids and runtime aliases."""
    model = str(model or "").strip()
    if not model or not modes:
        return ""
    exact = modes.get(model)
    if exact:
        return exact
    lowered = model.lower()
    for key, mode in modes.items():
        if str(key or "").strip().lower() == lowered:
            return mode

    requested_tokens = _model_id_tokens(model)
    if not requested_tokens:
        return ""
    matches: List[str] = []
    for key, mode in modes.items():
        configured_tokens = _model_id_tokens(key)
        if not configured_tokens:
            continue
        if configured_tokens == requested_tokens:
            matches.append(mode)
        elif (
            len(requested_tokens) >= 2
            and len(configured_tokens) > len(requested_tokens)
            and configured_tokens[: len(requested_tokens)] == requested_tokens
        ):
            matches.append(mode)
    return matches[0] if len(matches) == 1 else ""


def _parse_model_tool_modes(raw: Any) -> Dict[str, str]:
    if not raw:
        return {}
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    modes: Dict[str, str] = {}
    for key, value in data.items():
        model_id = str(key or "").strip()
        mode = _normalize_model_tool_surface(value)
        if model_id and mode:
            modes[model_id] = mode
    return modes


def _endpoint_lookup_keys(endpoint_url: str) -> List[str]:
    """Candidate ModelEndpoint.base_url keys for a runtime chat URL."""
    raw = (endpoint_url or "").strip()
    keys: List[str] = []

    def add(value: str):
        value = (value or "").strip()
        if value and value not in keys:
            keys.append(value)
        trimmed = value.rstrip("/")
        if trimmed and trimmed not in keys:
            keys.append(trimmed)
        if trimmed and f"{trimmed}/" not in keys:
            keys.append(f"{trimmed}/")

    add(raw)
    try:
        from src.endpoint_resolver import normalize_base
        add(normalize_base(raw))
    except Exception:
        pass
    return keys


def _configured_endpoints(
    db,
    endpoint_url: str,
    owner: Optional[str] = None,
    headers: Optional[Dict] = None,
    endpoint_id: Optional[str] = None,
) -> list:
    """The saved endpoints that a runtime chat URL can stand for."""
    from core.database import ModelEndpoint as _ME

    endpoints = []
    seen_ids = set()
    if endpoint_id:
        query = db.query(_ME).filter(_ME.id == endpoint_id)
        if owner:
            from src.auth_helpers import owner_filter

            query = owner_filter(query, _ME, owner)
        endpoints = [row for row in [query.first()] if row is not None]
    if not endpoints:
        for key in _endpoint_lookup_keys(endpoint_url):
            query = db.query(_ME).filter(_ME.base_url == key)
            if owner:
                from src.auth_helpers import owner_filter

                query = owner_filter(query, _ME, owner)
            rows = query.all() if hasattr(query, "all") else [query.first()]
            for row in rows:
                row_id = getattr(row, "id", None)
                if row is not None and row_id not in seen_ids:
                    seen_ids.add(row_id)
                    endpoints.append(row)
    # Two accounts can share one address. The request headers tell them apart.
    if headers is not None and len(endpoints) > 1:
        from src.endpoint_resolver import build_headers, resolve_endpoint_runtime

        expected_headers = {
            str(key).lower(): str(value)
            for key, value in (headers or {}).items()
        }
        matched = []
        for candidate in endpoints:
            runtime_base, api_key = resolve_endpoint_runtime(candidate, owner=owner)
            candidate_headers = {
                str(key).lower(): str(value)
                for key, value in build_headers(api_key, runtime_base).items()
            }
            if candidate_headers == expected_headers:
                matched.append(candidate)
        if matched:
            endpoints = matched
    return endpoints


def endpoint_supports_tools(
    endpoint_url: str,
    owner: Optional[str] = None,
    headers: Optional[Dict] = None,
) -> Optional[bool]:
    """The endpoint's own setting for native tools, or None for automatic."""
    try:
        from core.database import SessionLocal as _SL

        db = _SL()
        try:
            settings = {endpoint.supports_tools for endpoint in
                        _configured_endpoints(db, endpoint_url, owner=owner, headers=headers)}
        finally:
            db.close()
    except Exception as exc:
        logger.debug("endpoint tool support lookup failed: %s", exc)
        return None
    # Accounts that disagree leave the choice to the provider.
    return settings.pop() if len(settings) == 1 else None


def _configured_model_tool_surface_raw(
    endpoint_url: str,
    model: str,
    owner: Optional[str] = None,
    headers: Optional[Dict] = None,
    endpoint_id: Optional[str] = None,
) -> str:
    """Return explicit per-model tool schema preference, if configured."""
    model = str(model or "").strip()
    if not model:
        return ""
    try:
        from core.database import SessionLocal as _SL

        db = _SL()
        try:
            for endpoint in _configured_endpoints(
                    db, endpoint_url, owner=owner, headers=headers, endpoint_id=endpoint_id):
                modes = _parse_model_tool_modes(getattr(endpoint, "model_tool_modes", None))
                mode = _model_tool_mode_for_model(modes, model)
                if mode:
                    return mode
        finally:
            db.close()
    except Exception as exc:
        logger.debug("model tool surface lookup failed: %s", exc)
    # With no explicit per-model override, model naming selects one of the two
    # schema profiles. Settings may intentionally override this default.
    from src.model_profiles import (
        ODYSSEUS_COMPACT_TOOL_SCHEMA_PROFILE,
        tool_schema_profile,
    )

    if tool_schema_profile(model) == ODYSSEUS_COMPACT_TOOL_SCHEMA_PROFILE:
        return "compact"
    return ""


def _configured_model_tool_surface(
    endpoint_url: str,
    model: str,
    owner: Optional[str] = None,
    headers: Optional[Dict] = None,
    endpoint_id: Optional[str] = None,
) -> str:
    """Tool surface as the harness sees it: Ajax Spec runs the compact runtime
    (same dispatch, prompts, completions); only Spec hooks read the raw mode."""
    value = _configured_model_tool_surface_raw(
        endpoint_url,
        model,
        owner=owner,
        headers=headers,
        endpoint_id=endpoint_id,
    )
    return "compact" if value == "spec" else value


__all__ = [
    "_MODEL_TOOL_SURFACES",
    "_configured_model_tool_surface",
    "_configured_model_tool_surface_raw",
    "_endpoint_lookup_keys",
    "_model_id_tokens",
    "_model_tool_mode_for_model",
    "_normalize_model_tool_surface",
    "_parse_model_tool_modes",
    "endpoint_supports_tools",
]
