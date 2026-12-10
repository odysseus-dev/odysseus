"""Resolve document style without borrowing a different owner's private text."""
from src.owner_identity import auth_disabled, is_default_local_owner, is_request_sentinel_owner, owner_key

DOCUMENT_STYLE_KEY = "document_writing_style"
MAX_PERSONAL_STYLE_CHARS = 8000


def _style_text(value):
    return value.strip() if isinstance(value, str) else ""


def may_use_admin_style(owner):
    key = owner_key(owner)
    if is_request_sentinel_owner(key):
        return False
    # Auth-disabled is an explicit local operator context, not permission for
    # persisted named-owner background tasks to inherit a different style.
    if auth_disabled():
        return not key or is_default_local_owner(key)
    if not key or is_default_local_owner(key):
        return False
    from src.tool_security import owner_is_admin_or_single_user
    return owner_is_admin_or_single_user(key)


def document_style_for_owner(owner, *, settings=None, can_manage=None):
    """The legacy admin/local setting is never a member's default."""
    if can_manage is None:
        can_manage = may_use_admin_style(owner)
    if can_manage:
        if settings is None:
            from src.settings import load_settings
            settings = load_settings()
        return _style_text(settings.get(DOCUMENT_STYLE_KEY))
    key = owner_key(owner)
    if not key or is_request_sentinel_owner(key) or is_default_local_owner(key):
        return ""
    from routes.prefs_routes import _load_for_user
    return _style_text(_load_for_user(key).get(DOCUMENT_STYLE_KEY))[:MAX_PERSONAL_STYLE_CHARS]


def email_conventions(settings, account_id, *, allow_global):
    """Select an already owner-verified account's conventions, never guess."""
    by_account = settings.get("email_writing_styles_by_account")
    if account_id and isinstance(by_account, dict):
        style = _style_text(by_account.get(account_id))
        if style:
            return style
    return _style_text(settings.get("email_writing_style")) if allow_global else ""


def require_email_style_account(account_id, owner):
    """Use the existing mailbox ownership boundary; require a live local row too."""
    from fastapi import HTTPException

    key = owner_key(owner)
    local_operator = auth_disabled() and (not key or is_default_local_owner(key))
    if not local_operator and (not key or is_request_sentinel_owner(key) or is_default_local_owner(key)):
        raise HTTPException(401, "Not authenticated")
    if not account_id:
        return
    if local_operator:
        # The historical owner check bypasses ownerless requests. A deleted
        # account must not make its stale settings readable even in local mode.
        from core.database import SessionLocal, EmailAccount
        with SessionLocal() as db:
            if db.get(EmailAccount, account_id) is None:
                raise HTTPException(404, "Account not found")
    else:
        from routes.email.email_helpers import _assert_owns_account
        _assert_owns_account(account_id, owner)


def email_style_for_owner(settings, account_id, owner):
    """Prompt consumers recheck ownership even after cache hits."""
    try:
        require_email_style_account(account_id, owner)
    except Exception:
        return ""
    return email_conventions(settings, account_id, allow_global=may_use_admin_style(owner))
