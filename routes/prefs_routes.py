"""User preferences API — per-user key/value store backed by a JSON file."""
import json
import os
from typing import Any, Optional
from anyio import to_thread
from fastapi import APIRouter, HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool
from core.atomic_io import atomic_write_json, store_transaction
from src.auth_helpers import get_current_user, is_delegated_credential
from src.owner_identity import auth_disabled, owner_key, is_request_sentinel_owner, is_default_local_owner
from src.document_writing_style import DOCUMENT_STYLE_KEY, MAX_PERSONAL_STYLE_CHARS
from src.constants import USER_PREFS_FILE

PREFS_FILE = USER_PREFS_FILE
_MAX_PATCH_KEYS = 32
# These values must not be inherited from, or written into, the first named
# account when auth is disabled. A private prose style is not a shared default.
_SINGLE_USER_SCOPED_KEYS = (
    "foreground_fallback_enabled",
    "foreground_model_fallbacks",
    "document_writing_style",
)


def _load():
    """Only absence/empty storage is an empty configuration."""
    from core.optional_json import OptionalJSONError, read_optional_json
    prefs = read_optional_json(PREFS_FILE)
    if "_users" in prefs and not isinstance(prefs["_users"], dict):
        raise OptionalJSONError("Invalid preferences owner namespace; preserve and repair the original")
    return prefs


def _save(prefs):
    # Transactions hold the existing store lock across read/modify/write.
    # Recheck the file before replacement, without changing the writer seam.
    from core.optional_json import read_optional_json
    read_optional_json(PREFS_FILE)
    atomic_write_json(PREFS_FILE, prefs, indent=2, reject_symlink=True)


def _existing_owner_prefs(users, owner):
    """Do not overwrite an existing unrecognized owner record."""
    from core.optional_json import OptionalJSONError
    existing = users.get(owner, {})
    if not isinstance(existing, dict):
        raise OptionalJSONError("Invalid owner preferences; preserve and repair the original")
    return dict(existing)


@store_transaction(lambda: PREFS_FILE)
def purge_user_prefs(target_owner: str) -> int:
    """Remove all per-user preference entries matching target_owner.

    Fails closed on unreadable or corrupt preference files so account deletion
    cannot silently leave stale preferences behind for a reused username.
    """
    norm = str(target_owner or "").strip().lower()
    if not norm:
        return 0
    prefs = _load()
    users_map = prefs.get("_users")
    if not isinstance(users_map, dict):
        return 0
    keys_to_drop = [k for k in list(users_map) if str(k).strip().lower() == norm]
    if not keys_to_drop:
        return 0
    for key in keys_to_drop:
        users_map.pop(key, None)
    _save(prefs)
    return len(keys_to_drop)


def _load_for_user(user: Optional[str] = None) -> dict:
    """Load preferences for a specific user."""
    all_prefs = _load()
    users = all_prefs.get("_users")
    if isinstance(users, dict):
        if user is None:
            # Auth disabled — return first user's prefs for backward compat
            first_key = next(iter(users), None)
            prefs = _existing_owner_prefs(users, first_key) if first_key is not None else {}
            # Private style and foreground consent are never borrowed from
            # a named owner. Auth-disabled operation has a separate flat/root
            # value that remains inert when authentication is enabled again.
            for key in _SINGLE_USER_SCOPED_KEYS:
                prefs.pop(key, None)
                if key in all_prefs:
                    prefs[key] = all_prefs[key]
            return prefs
        return _existing_owner_prefs(users, user)
    # A legacy flat store belongs only to auth-disabled single-user mode.
    # Copying it into the first named user's new `_users` record during an
    # auth transition would silently transfer another user's preferences and,
    # critically, foreground fallback consent. Named owners therefore start
    # with an empty record and must write their own preferences explicitly.
    return dict(all_prefs) if user is None else {}


@store_transaction(lambda: PREFS_FILE)
def _update_for_user(user: Optional[str], updates: dict) -> dict:
    """Transactionally update a subset of preferences for a user."""
    all_prefs = _load()
    if user is None:
        users = all_prefs.get("_users")
        if isinstance(users, dict):
            first_key = next(iter(users), None)
            if first_key is not None:
                existing_named = _existing_owner_prefs(users, first_key)
                for key, val in updates.items():
                    if key in _SINGLE_USER_SCOPED_KEYS:
                        if val is None:
                            all_prefs.pop(key, None)
                        else:
                            all_prefs[key] = val
                    else:
                        if val is None:
                            existing_named.pop(key, None)
                        else:
                            existing_named[key] = val
                users[first_key] = existing_named
                _save(all_prefs)
                res = dict(existing_named)
                for key in _SINGLE_USER_SCOPED_KEYS:
                    res.pop(key, None)
                    if key in all_prefs:
                        res[key] = all_prefs[key]
                return res
        all_prefs = dict(all_prefs)
        for key, val in updates.items():
            if val is None:
                all_prefs.pop(key, None)
            else:
                all_prefs[key] = val
        _save(all_prefs)
        return dict(all_prefs)

    if not isinstance(all_prefs.get("_users"), dict):
        all_prefs = dict(all_prefs)
        all_prefs["_users"] = {}
    users = all_prefs["_users"]
    user_prefs = _existing_owner_prefs(users, user)
    for key, val in updates.items():
        if val is None:
            user_prefs.pop(key, None)
        else:
            user_prefs[key] = val
    users[user] = user_prefs
    _save(all_prefs)
    return dict(user_prefs)


async def _update_off_loop(user: Optional[str], updates: dict) -> dict:
    """Run the whole locked read-modify-write on a worker thread.

    ``_update_for_user`` blocks on a cross-process file lock, which must not
    happen on the event-loop thread. The entire transaction runs in one worker
    call, so the lock still covers the read, merge, and atomic replace.

    A worker thread cannot be interrupted. If the awaiting request is
    cancelled, the request stops waiting but the queued transaction still
    runs to completion exactly once and releases the lock, so the store is
    never left locked or half written. The write may therefore be applied
    even though no response is delivered to the cancelled caller.
    """
    return await to_thread.run_sync(_update_for_user, user, updates, abandon_on_cancel=True)


@store_transaction(lambda: PREFS_FILE)
def _mutate_for_user(user: Optional[str], mutator) -> Any:
    """Transactionally mutate preferences for a user under the store lock.

    ``mutator`` receives the user's mutable preference dictionary. Any
    modifications made to the dictionary are persisted to the store.
    If ``mutator`` raises an exception, the transaction is aborted and
    nothing is written.
    """
    all_prefs = _load()
    if user is None:
        users = all_prefs.get("_users")
        if isinstance(users, dict):
            first_key = next(iter(users), None)
            if first_key is not None:
                target = _existing_owner_prefs(users, first_key)
                # Work on the local view, not on the named user's private
                # scoped values. Restore those values after the mutation.
                named_scoped = {key: target.pop(key) for key in _SINGLE_USER_SCOPED_KEYS if key in target}
                for key in _SINGLE_USER_SCOPED_KEYS:
                    if key in all_prefs:
                        target[key] = all_prefs[key]
                res = mutator(target)
                named_target = dict(target)
                for key in _SINGLE_USER_SCOPED_KEYS:
                    if key in target:
                        all_prefs[key] = target[key]
                        named_target.pop(key, None)
                    else:
                        all_prefs.pop(key, None)
                named_target.update(named_scoped)
                users[first_key] = named_target
                _save(all_prefs)
                return res
        all_prefs = dict(all_prefs)
        res = mutator(all_prefs)
        _save(all_prefs)
        return res

    if not isinstance(all_prefs.get("_users"), dict):
        all_prefs = dict(all_prefs)
        all_prefs["_users"] = {}
    users = all_prefs["_users"]
    target = _existing_owner_prefs(users, user)
    res = mutator(target)
    users[user] = target
    _save(all_prefs)
    return res


async def _mutate_off_loop(user: Optional[str], mutator) -> Any:
    """Run a transactional mutation on a worker thread off the event loop."""
    return await run_in_threadpool(_mutate_for_user, user, mutator)


@store_transaction(lambda: PREFS_FILE)
def _save_for_user(user: Optional[str], prefs: dict):
    """Save preferences for a specific user."""
    all_prefs = _load()
    if user is None:
        # Auth disabled. If the store is already multi-user (e.g. auth was
        # turned off on a deployment that previously ran multi-user), writing
        # `prefs` flat would overwrite the whole `_users` map and destroy every
        # other user's preferences. Instead write back into the same (first)
        # slot _load_for_user(None) reads from, preserving the others.
        users = all_prefs.get("_users")
        if isinstance(users, dict):
            first_key = next(iter(users), None)
            if first_key is not None:
                existing_named = _existing_owner_prefs(users, first_key)
                named_scoped = {
                    key: existing_named[key]
                    for key in _SINGLE_USER_SCOPED_KEYS
                    if key in existing_named
                }
                users[first_key] = {
                    key: value
                    for key, value in prefs.items()
                    if key not in _SINGLE_USER_SCOPED_KEYS
                }
                users[first_key].update(named_scoped)
                for key in _SINGLE_USER_SCOPED_KEYS:
                    if key in prefs:
                        all_prefs[key] = prefs[key]
                _save(all_prefs)
                return
        _save(prefs)
        return
    if not isinstance(all_prefs.get("_users"), dict):
        # Preserve the flat single-user object as inert legacy data while
        # creating the first named-owner namespace. In particular, historical
        # fallback values must not be deleted or copied into the new owner.
        all_prefs = dict(all_prefs)
        all_prefs["_users"] = {}
    _existing_owner_prefs(all_prefs["_users"], user)
    all_prefs["_users"][user] = prefs
    _save(all_prefs)


# These keys are owned by typed calendar endpoints or the internal owner map.
# Generic user JSON must not be persisted in an encryption-bearing namespace.
_RESERVED_PREF_KEYS = frozenset({"_users", "caldav", "caldav_accounts"})


def _reject_reserved_updates(keys):
    if _RESERVED_PREF_KEYS.intersection(keys):
        raise HTTPException(400, "Use the dedicated calendar configuration API for credential settings")


def _private_style_access(request, user):
    return not is_delegated_credential(request) and (
        auth_disabled() or bool(owner_key(user) and not is_request_sentinel_owner(user)
                                and not is_default_local_owner(user))
    )


def _validate_private_style_update(request, user, updates):
    if DOCUMENT_STYLE_KEY not in updates:
        return
    if not _private_style_access(request, user):
        raise HTTPException(403, "Writing style requires an interactive session")
    style = updates[DOCUMENT_STYLE_KEY]
    if style is not None and (not isinstance(style, str) or len(style) > MAX_PERSONAL_STYLE_CHARS):
        raise HTTPException(400, "style must be a string of at most 8000 characters")


def _validate_custom_themes_update(updates):
    if "custom-themes" not in updates and "theme" not in updates:
        return
    from src.theme_palette import validate_custom_themes_pref, validate_theme_pref
    try:
        if "custom-themes" in updates:
            validate_custom_themes_pref(updates["custom-themes"])
        if "theme" in updates:
            validate_theme_pref(updates["theme"])
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


# Browser preferences affect the server-shared live browser, so only
# administrators (or single-user installs) may modify them.
_ADMIN_BROWSER_PREF_KEYS = frozenset({
    "browser_block_adult",
    "browser_block_ads",
    "browser_home_url",
    "browser_clear_on_close",
})


def _is_browser_pref_key(key: str) -> bool:
    return key in _ADMIN_BROWSER_PREF_KEYS or key.startswith("browser_")


def _prepare_browser_pref_updates(user: Optional[str], updates: dict, *, allow_none_delete: bool = False) -> dict:
    browser_keys = [k for k in updates if _is_browser_pref_key(k)]
    if not browser_keys:
        return updates
    from src.tool_security import owner_is_admin_or_single_user
    if not owner_is_admin_or_single_user(user):
        raise HTTPException(
            403,
            "Browser is shared by everyone on this server, so only an administrator can change its settings",
        )
    normalized = dict(updates)
    for key in browser_keys:
        val = normalized[key]
        if allow_none_delete and val is None:
            continue
        if key == "browser_home_url":
            from src.live_browser import LiveBrowserError, normalize_home_url
            try:
                normalized[key] = normalize_home_url(val)
            except LiveBrowserError as exc:
                raise HTTPException(400, str(exc)) from exc
        elif key in {"browser_clear_on_close", "browser_block_ads"}:
            normalized[key] = bool(val)
    return normalized


async def _apply_browser_pref_updates(prefs: dict, keys) -> None:
    touched = [k for k in keys if k in _ADMIN_BROWSER_PREF_KEYS]
    if not touched:
        return
    from src.live_browser import live_browser
    for key in touched:
        try:
            if key == "browser_block_adult":
                await live_browser.apply_adult_block(bool(prefs.get(key)))
            elif key == "browser_block_ads":
                await live_browser.apply_ad_block(bool(prefs.get(key)))
            elif key == "browser_home_url":
                live_browser.set_home_url(prefs.get(key) or "")
            elif key == "browser_clear_on_close":
                live_browser.set_clear_on_close(bool(prefs.get(key)))
        except Exception:
            pass


def setup_prefs_routes():
    router = APIRouter(prefix="/api/prefs", tags=["preferences"])

    @router.get("")
    async def get_all_prefs(request: Request, response: Response):
        user = get_current_user(request)
        prefs = _load_for_user(user)
        if not _private_style_access(request, user):
            prefs.pop(DOCUMENT_STYLE_KEY, None)
        if DOCUMENT_STYLE_KEY in prefs:
            response.headers["Cache-Control"] = "no-store"
        return prefs

    @router.get("/{key}")
    async def get_pref(request: Request, response: Response, key: str):
        user = get_current_user(request)
        if key == DOCUMENT_STYLE_KEY:
            if not _private_style_access(request, user):
                raise HTTPException(403, "Writing style requires an interactive session")
            response.headers["Cache-Control"] = "no-store"
        prefs = _load_for_user(user)
        return {"key": key, "value": prefs.get(key)}

    @router.put("/{key}")
    async def set_pref(request: Request, key: str, body: dict):
        user = get_current_user(request)
        _reject_reserved_updates((key,))
        value = body.get("value") if isinstance(body, dict) else None
        updates = _prepare_browser_pref_updates(user, {key: value}, allow_none_delete=False)
        _validate_private_style_update(request, user, updates)
        _validate_custom_themes_update(updates)
        prefs = await _update_off_loop(user, updates)
        await _apply_browser_pref_updates(prefs, (key,))
        return {"key": key, "value": prefs.get(key)}

    @router.patch("")
    async def set_prefs(request: Request, body: dict):
        """Write several preferences for the caller in one store write.

        Body: ``{"values": {key: value, ...}}``. A ``None`` value removes the
        key, matching ``PUT /api/prefs/{key}``. Related keys such as an
        endpoint and its model are applied together, so a failed request
        cannot leave half of a pair saved.
        """
        values = body.get("values") if isinstance(body, dict) else None
        if not isinstance(values, dict) or not values:
            raise HTTPException(400, "values must be a non-empty object")
        if len(values) > _MAX_PATCH_KEYS:
            raise HTTPException(400, f"at most {_MAX_PATCH_KEYS} preferences per request")
        if not all(isinstance(key, str) and key.strip() for key in values):
            raise HTTPException(400, "preference keys must be non-empty strings")
        user = get_current_user(request)
        _reject_reserved_updates(values)
        updates = _prepare_browser_pref_updates(user, values, allow_none_delete=True)
        _validate_private_style_update(request, user, updates)
        _validate_custom_themes_update(updates)
        prefs = await _update_off_loop(user, updates)
        await _apply_browser_pref_updates(prefs, updates.keys())
        return {"values": {key: prefs.get(key) for key in values}}

    return router
