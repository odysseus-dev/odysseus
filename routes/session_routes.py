# routes/session_routes.py
import asyncio
import re
import html
import json
import uuid
import time
from pathlib import Path
from datetime import datetime
from fastapi import APIRouter, Form, HTTPException, Response, Request, Depends, Query
import logging

from core.session_manager import SessionManager
from core.models import ChatMessage
from src.request_models import SessionResponse
from core.database import Session as DbSession, SessionLocal, Document, GalleryImage, utcnow_naive
from src.auth_helpers import (
    effective_user,
    _auth_disabled,
    owner_filter,
    is_delegated_credential,
    require_chat_api_token_scope,
)
from src.owner_identity import DEFAULT_LOCAL_OWNER
from src.generated_images import invalidate_generated_image_thumbnails
from src.session_image_cleanup import _generated_image_path_for_cleanup, session_image_refs
from src.session_actions import is_session_recently_active
from src.upload_handler import reserve_message_upload_references
from src.stopped_answers import is_cancelled_placeholder, is_stopped_record, shown_content
from src.tool_approval_scopes import sanitize_client_message_metadata


def _sanitize_export_filename(name: str) -> str:
    """Return a conservative filename safe for Content-Disposition."""
    name = name if isinstance(name, str) else ""
    name = re.sub(r"[^A-Za-z0-9._-]", "_", name)
    return name[:128]


# Blind-compare helper sessions are created with this name prefix. Their real
# model must never surface in the session list / sidebar — otherwise a blind
# comparison can be de-anonymized before the user votes (issue #1285).
COMPARE_SESSION_PREFIX = "[CMP] "


def _public_model(name: str, model: str) -> str:
    """Blank out the real model of blind-compare helper sessions so the
    session list can't be used to map a neutral pane label ("Model A") back
    to its model. The Compare UI tracks models client-side, so hiding it here
    costs the sidebar nothing. See issue #1285."""
    if (name or "").startswith(COMPARE_SESSION_PREFIX):
        return ""
    return model


def _content_to_text(content) -> str:
    """Flatten a message's content to plain text for text-based exports.

    History entries carry three shapes: a plain string, a multimodal list of
    content blocks (vision/image attachments), or None (assistant turns that
    persisted only native tool_calls). The txt/html/md exporters join and
    string-munge this value, so a list crashed the export (TypeError on join,
    AttributeError on .replace) and None rendered as the literal "None".
    Coerce to the text blocks, returning "" for anything without text.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            b.get("text", "") for b in content
            if isinstance(b, dict) and b.get("text")
        )
    return ""


def _context_info_skill_inventory(
    skills_manager, owner: str | None, limit: int = 80
) -> list[dict]:
    """Compact skill metadata for TUI context/status/autocomplete.

    This intentionally exposes only the skill index fields. Full SKILL.md
    bodies remain behind manage_skills/view so context_info cannot become a
    prompt/body dump path.
    """
    if not skills_manager:
        return []
    try:
        indexed = skills_manager.index_for(owner=owner, active_toolsets=None)
    except Exception:
        return []
    try:
        loaded = skills_manager.load(owner=owner)
    except Exception:
        loaded = []
    paths_by_name = {
        str(skill.get("name") or ""): str(skill.get("path") or "").strip()
        for skill in loaded
        if isinstance(skill, dict)
    }
    out: list[dict] = []
    seen: set[str] = set()
    for row in indexed:
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or "").strip()
        if not name or name in seen:
            continue
        item = {"name": name}
        description = str(row.get("description") or "").strip()
        if description:
            item["description"] = description
        path = paths_by_name.get(name, "")
        if path:
            item["source"] = f"file: {path}"
        out.append(item)
        seen.add(name)
        if len(out) >= limit:
            break
    return out


def _context_info_tool_inventory(limit: int = 80) -> list[dict]:
    """Compact built-in tool metadata for TUI context/status/autocomplete."""
    try:
        from src.tool_index import BUILTIN_TOOL_DESCRIPTIONS
    except Exception:
        return []
    out: list[dict] = []
    for name, description in BUILTIN_TOOL_DESCRIPTIONS.items():
        clean_name = str(name or "").strip()
        if not clean_name:
            continue
        item = {"name": clean_name, "source": "backend"}
        clean_description = re.sub(r"\s+", " ", str(description or "")).strip()
        if clean_description:
            item["description"] = clean_description[:280]
        out.append(item)
        if len(out) >= limit:
            break
    return out


def _context_info_agents_md_inventory(workspace: str | None, limit: int = 8) -> list[dict]:
    """Compact AGENTS.md path metadata for the active workspace.

    Bodies intentionally stay on disk. The TUI can read a selected file only
    when the user asks for `/agent <path> --show`.
    """
    try:
        from src.tool_execution import vet_workspace
        root = vet_workspace(workspace or "")
    except Exception:
        root = None
    if not root:
        return []

    start = Path(root).resolve()
    candidates = []
    current = start
    while True:
        candidate = current / "AGENTS.md"
        if candidate.is_file():
            candidates.append(candidate)
        if current.parent == current:
            break
        current = current.parent
        if len(candidates) >= limit:
            break

    # Codex-style precedence reads parent instructions before child overrides.
    out: list[dict] = []
    seen: set[str] = set()
    for candidate in reversed(candidates):
        path = str(candidate)
        if path in seen:
            continue
        out.append({"path": path, "source": "workspace"})
        seen.add(path)
        if len(out) >= limit:
            break
    return out


def _message_role(message) -> str:
    if isinstance(message, ChatMessage):
        return message.role or ""
    if isinstance(message, dict):
        return message.get("role", "") or ""
    return getattr(message, "role", "") or ""


def _message_text(message) -> str:
    if isinstance(message, ChatMessage):
        content = message.content
    elif isinstance(message, dict):
        content = message.get("content")
    else:
        content = getattr(message, "content", None)
    return _content_to_text(content)


def _message_metadata(message) -> dict:
    if isinstance(message, ChatMessage):
        metadata = message.metadata
    elif isinstance(message, dict):
        metadata = message.get("metadata")
    else:
        metadata = getattr(message, "metadata", None)
    return metadata if isinstance(metadata, dict) else {}


def _reject_compact_during_active_run(session_id: str) -> None:
    from src import agent_runs
    if (
        agent_runs.is_active(session_id)
        or session_id in agent_runs.foreground_http_streams
        or agent_runs.is_hv2_turn_active(session_id)
    ):
        raise HTTPException(409, "Session has an active run; try compacting after it finishes")


def _verify_session_owner(request: Request, session_id: str, session_manager=None):
    """Verify ownership and return the chat's identity: its owner and incarnation.

    Authenticated requests must match the stored DB or in-memory owner. When
    auth is disabled and no user is present, treat the app as single-user mode:
    verify that the session exists, but do not compare its stored owner. This
    keeps QA/dev instances with AUTH_ENABLED=false from rejecting owner-stamped
    rows created while auth was previously enabled. The identity then names the
    local operator, so it stays the same when the hourly sweep gives the chat to
    an account while it is being answered.
    """
    user = effective_user(request)
    if not user and not _auth_disabled():
        raise HTTPException(401, "Authentication required")
    db = SessionLocal()
    try:
        row = db.query(DbSession.owner, DbSession.incarnation).filter(DbSession.id == session_id).first()
    finally:
        db.close()
    if row is not None:
        if user and row.owner != user:
            raise HTTPException(404, f"Session {session_id} not found")
        return (row.owner if user else DEFAULT_LOCAL_OWNER), row.incarnation
    # No DB row — allow the caller to act on an in-memory ghost they own.
    if session_manager is not None:
        ghost = getattr(session_manager, "sessions", {}).get(session_id)
        if ghost is not None and (not user or getattr(ghost, "owner", None) == user):
            return
    raise HTTPException(404, f"Session {session_id} not found")

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api",
    tags=["sessions"],
    dependencies=[Depends(require_chat_api_token_scope)],
)

def _current_user_is_admin(request: Request, user: str | None) -> bool:
    if is_delegated_credential(request):
        return False
    if not user:
        return False
    auth_mgr = getattr(request.app.state, "auth_manager", None)
    is_admin = getattr(auth_mgr, "is_admin", None)
    if not callable(is_admin):
        return False
    try:
        return bool(is_admin(user))
    except Exception:
        return False


def _reject_raw_endpoint_url_for_non_admin(
    request: Request,
    user: str | None,
    endpoint_id: str | None,
    endpoint_url: str | None,
) -> None:
    """Require registered endpoints for signed-in non-admin session changes."""
    if endpoint_id and endpoint_id.strip():
        return
    if not endpoint_url:
        return
    # Raw URLs make the server dial whatever host the request supplies. For
    # non-admin users, require a saved endpoint row so normal owner scoping and
    # endpoint validation have already happened.
    if user and not _current_user_is_admin(request, user):
        raise HTTPException(403, "Choose a registered model endpoint")


def _reject_delegated_session_options(
    request: Request,
    *,
    skip_validation: bool = False,
    api_key: str | None = None,
) -> None:
    """Keep bearer credentials from exercising interactive-admin options."""
    if is_delegated_credential(request) and (
        skip_validation or bool((api_key or "").strip())
    ):
        raise HTTPException(
            403,
            "API tokens cannot supply endpoint credentials or skip endpoint validation",
        )


def _persist_session_headers(session_id: str, headers: dict | None) -> bool:
    """Persist endpoint auth headers for DB-backed session metadata."""
    delays = (0.05, 0.15, 0.35)
    last_exc: Exception | None = None
    for attempt in range(len(delays) + 1):
        db = SessionLocal()
        try:
            db_session = db.query(DbSession).filter(DbSession.id == session_id).first()
            if db_session:
                db_session.headers = headers or {}
                db_session.updated_at = utcnow_naive()
                db.commit()
            return True
        except Exception as exc:
            db.rollback()
            last_exc = exc
            if attempt >= len(delays):
                break
            if "database is locked" not in str(exc).lower():
                break
            time.sleep(delays[attempt])
        finally:
            db.close()

    logger.warning(
        "Failed to persist headers for session %s; continuing with in-memory headers: %s",
        session_id,
        last_exc,
    )
    return False


_HIDDEN_SYSTEM_SESSION_NAMES = {
    "[Task] Chat Sessions Tidy",
    "[Task] Documents Tidy",
    "[Task] Memory Tidy",
    "[Task] Research Tidy",
    "[Task] Email Mark Boundaries",
    "[Task] Email Tags",
    "[Task] Skills Audit",
}


def _is_hidden_session_name(name: str | None) -> bool:
    """Return whether a system session should be omitted from the sidebar list.

    Incognito visibility is controlled by explicit persisted `is_incognito`
    metadata, never by ordinary display names like Nobody or Incognito.
    """
    clean = (name or "").strip()
    return (
        clean in _HIDDEN_SYSTEM_SESSION_NAMES
        or clean.startswith("SFT trace batch ")
    )


def _pick_endpoint_for_sort(owner=None):
    """Pick model endpoint for auto-sort LLM call — uses utility endpoint setting, falls back to default."""
    from src.endpoint_resolver import resolve_endpoint
    # Try utility endpoint first (what the user configured for background tasks)
    url, model, headers = resolve_endpoint("utility", owner=owner)
    if url and model:
        return url, model, headers
    # Fall back to task endpoint
    try:
        from src.task_endpoint import resolve_task_endpoint
        url, model, headers = resolve_task_endpoint(owner=owner)
        if url and model:
            return url, model, headers
    except Exception:
        pass
    # Fall back to default
    url, model, headers = resolve_endpoint("default", owner=owner)
    if url and model:
        return url, model, headers
    return None, None, None

def setup_session_routes(
    session_manager: SessionManager,
    config: dict,
    webhook_manager=None,
    upload_handler=None,
    skills_manager=None,
):
    """Setup session routes with the provided manager and config"""

    REQUEST_TIMEOUT = config.get("REQUEST_TIMEOUT", 20)
    SESSION_MODEL_VALIDATION_TIMEOUT = min(float(REQUEST_TIMEOUT or 20), 3.0)
    OPENAI_API_KEY = config.get("OPENAI_API_KEY")
    SESSIONS_FILE = config.get("SESSIONS_FILE")
    
    @router.get("/sessions")
    def list_sessions(request: Request):
        user = effective_user(request)
        active_incognito_id = str(request.query_params.get("active_incognito_id") or "").strip()
        # Lazy purge: clean up orphaned explicitly-marked incognito sessions for
        # THIS owner only, protecting active streams, active runs, active_incognito_id,
        # and recent sessions inside a single transaction.
        try:
            from src.incognito_cleanup import purge_incognito_sessions
            purge_incognito_sessions(
                owner=user,
                single_user_mode=(not user and _auth_disabled()),
                startup_mode=False,
                active_incognito_id=active_incognito_id,
                session_manager=session_manager,
            )
        except Exception as exc:
            logger.debug("Lazy incognito purge skipped (%s)", type(exc).__name__)
        user_sessions = session_manager.get_sessions_for_user(user)
        # The sidebar must be backed by persisted DB rows. SessionManager only
        # hydrates a bounded recent cache at startup, so older-but-valid
        # conversations can disappear after refresh if this endpoint trusts
        # memory as the source of truth.
        db = SessionLocal()
        try:
            q = (
                db.query(DbSession)
                .filter(
                    DbSession.archived == False,
                    DbSession.is_incognito == False,
                )
                .order_by(DbSession.is_important.desc(), DbSession.updated_at.desc())
            )
            q = owner_filter(q, DbSession, user)
            rows = [
                row for row in q.all()
                if not _is_hidden_session_name(row.name)
            ]
            # Sessions with active documents that have content
            from sqlalchemy import func
            doc_session_ids = set(
                r[0] for r in owner_filter(
                    db.query(Document.session_id)
                    .filter(Document.is_active == True,
                            Document.current_content != None,
                            func.trim(Document.current_content) != ""),
                    Document, user)
                .distinct().all()
            )
            img_session_ids = set(
                r[0] for r in owner_filter(
                    db.query(GalleryImage.session_id)
                    .filter(GalleryImage.session_id != None),
                    GalleryImage, user)
                .distinct().all()
            )

            # Resolve saved routes without waiting for the frontend model catalog.
            from core.database import ModelEndpoint
            from src.endpoint_resolver import build_chat_url, normalize_base
            endpoint_routes = {}
            endpoint_query = owner_filter(db.query(ModelEndpoint).filter(ModelEndpoint.is_enabled == True), ModelEndpoint, user)
            for endpoint in endpoint_query.all():
                route_url = build_chat_url(normalize_base(endpoint.base_url or '')).rstrip('/')
                endpoint_routes.setdefault(route_url, []).append(endpoint)
            sessions = []
            for s in rows:
                if (
                    (s.message_count or 0) <= 0
                    and s.id not in doc_session_ids
                    and s.id not in img_session_ids
                    and s.id not in user_sessions
                ):
                    continue
                # Fall back to updated_at then created_at so sessions that
                # predate the column (or have no messages) still sort sanely.
                last_message_at = (
                    s.last_message_at.isoformat() if s.last_message_at
                    else (s.updated_at.isoformat() if s.updated_at
                          else (s.created_at.isoformat() if s.created_at else None))
                )
                matches = endpoint_routes.get((s.endpoint_url or '').rstrip('/'), [])
                bound_id = getattr(s, "endpoint_id", None)
                selected_endpoint = (
                    next((ep for ep in matches if ep.id == bound_id), None)
                    if bound_id else (matches[0] if len(matches) == 1 else None)
                )
                sessions.append({
                    "id": s.id,
                    "name": s.name,
                    "model": _public_model(s.name, s.model),
                    "endpoint_url": s.endpoint_url,
                    "endpoint_id": bound_id or (selected_endpoint.id if selected_endpoint else None),
                    "endpoint_name": selected_endpoint.name if selected_endpoint else None,
                    "rag": s.rag,
                    "archived": s.archived,
                    "is_incognito": bool(getattr(s, "is_incognito", False)),
                    "folder": s.folder,
                    "cwd": s.cwd,
                    "total_tokens": (s.total_input_tokens or 0) + (s.total_output_tokens or 0),
                    "total_cost_usd": s.total_cost_usd or 0.0,
                    "is_important": s.is_important or False,
                    "created_at": s.created_at.isoformat() if s.created_at else None,
                    "updated_at": s.updated_at.isoformat() if s.updated_at else None,
                    "last_message_at": last_message_at,
                    "has_documents": s.id in doc_session_ids,
                    "has_images": s.id in img_session_ids,
                    "mode": s.mode,
                    "thinking_mode": s.thinking_mode or "off",
                    "message_count": s.message_count or 0,
                    # The note this chat was started from (always in its context).
                    "note_scope_id": getattr(s, "note_scope_id", None),
                })
        finally:
            db.close()

        return sessions
    
    @router.post("/session", response_model=SessionResponse)
    def create_session(
        request: Request,
        name: str = Form(""),
        endpoint_url: str = Form(""),
        model: str = Form(""),
        rag: str = Form(None),
        skip_validation: str = Form(None),
        api_key: str = Form(""),
        endpoint_id: str = Form(""),
        cwd: str = Form(None),
        note_id: str = Form(""),
        note_focus_task: str = Form(""),
        incognito: str = Form(None),
    ):
        skip_val = str(skip_validation).lower() == "true"
        is_incognito = (
            incognito is True
            or (isinstance(incognito, str) and incognito.strip().lower() in ("1", "true", "yes"))
        )
        user = effective_user(request)
        # A chat started from a note: its agent may change that note only
        # (core.note_agent_scope). Runs are the owner's, so only the owner's
        # own note can be named here.
        scope_note_id = (note_id or "").strip()
        # The todo a per-item run is about, kept with the scope so every turn
        # of the chat shows it; it means nothing without a note.
        from core.note_agent_scope import parse_note_focus_task
        try:
            # Called directly (tests, internal callers), the parameter's
            # default is FastAPI's Form marker rather than "".
            scope_focus_task = parse_note_focus_task(note_focus_task if isinstance(note_focus_task, str) else "")
        except ValueError:
            raise HTTPException(400, "Invalid note_focus_task")
        if scope_focus_task and not scope_note_id:
            raise HTTPException(400, "note_focus_task needs note_id")
        if scope_note_id:
            from core.note_agent_scope import owned_note_query
            _db = SessionLocal()
            try:
                if owned_note_query(_db, user).filter_by(id=scope_note_id).first() is None:
                    raise HTTPException(404, "Note not found")
            finally:
                _db.close()
        _reject_delegated_session_options(
            request,
            skip_validation=skip_val,
            api_key=api_key,
        )
        endpoint_api_key = ""
        endpoint_base_url = ""
        _reject_raw_endpoint_url_for_non_admin(request, user, endpoint_id, endpoint_url)
        if endpoint_id and endpoint_id.strip():
            from core.database import ModelEndpoint
            from src.auth_helpers import owner_filter
            from src.endpoint_resolver import build_chat_url, normalize_base
            _db = SessionLocal()
            try:
                q = _db.query(ModelEndpoint).filter(
                    ModelEndpoint.id == endpoint_id.strip(),
                    ModelEndpoint.is_enabled == True,
                )
                if user:
                    q = owner_filter(q, ModelEndpoint, user)
                endpoint_row = q.first()
                if not endpoint_row:
                    raise HTTPException(400, "Model endpoint no longer exists")
                endpoint_base_url = endpoint_row.base_url or ""
                endpoint_api_key = endpoint_row.api_key or ""
                endpoint_url = build_chat_url(normalize_base(endpoint_base_url))
            finally:
                _db.close()

        if not endpoint_url and not skip_val:
            raise HTTPException(400, "endpoint_url is required (choose from /api/models)")

        model_to_use = model
        request_api_key = api_key.strip() if api_key else ""
        effective_api_key = request_api_key or endpoint_api_key
        validation_headers = None
        if effective_api_key:
            from src.endpoint_resolver import build_headers
            validation_headers = build_headers(effective_api_key, endpoint_base_url or endpoint_url)

        if skip_val:
            # skip_validation = trust the caller and do NOT probe /v1/models.
            # Used for custom endpoints AND for bare placeholder sessions with no
            # model at all (e.g. an email reply draft just needs a session to live
            # in). Probing here was 400-ing those with "Cannot reach /v1/models".
            pass
        elif not model_to_use:
            from src.llm_core import list_model_ids
            ids = list_model_ids(
                endpoint_url,
                timeout=SESSION_MODEL_VALIDATION_TIMEOUT,
                headers=validation_headers,
                owner=user,
                endpoint_id=endpoint_id.strip() if endpoint_id else None,
            )
            if not ids:
                raise HTTPException(400, "Cannot reach /v1/models")
            # Default to the first CHAT model — endpoints often list embedding/
            # tts/whisper models first (e.g. text-embedding-ada-002), which
            # can't hold a conversation.
            _NON_CHAT = ("text-embedding", "embedding", "tts-", "whisper",
                         "text-moderation", "moderation-", "dall-e", "rerank")
            chat_ids = [m for m in ids if not any(p in m.lower() for p in _NON_CHAT)]
            model_to_use = (chat_ids or ids)[0]
        else:
            from src.llm_core import list_model_ids
            import os as _os
            req_base = _os.path.basename(model_to_use.rstrip("/"))
            avail = list_model_ids(
                endpoint_url,
                timeout=SESSION_MODEL_VALIDATION_TIMEOUT,
                headers=validation_headers,
                owner=user,
                endpoint_id=endpoint_id.strip() if endpoint_id else None,
            )
            if not avail:
                raise HTTPException(400, "Cannot reach /v1/models")
            if model_to_use not in avail:
                found = None
                for a in avail:
                    if _os.path.basename(a.rstrip("/")) == req_base:
                        found = a
                        break
                if not found:
                    raise HTTPException(400,
                                        f"Model not found at server. Available: {', '.join(avail)}")
                model_to_use = found
        
        sid = str(uuid.uuid4())
        user = effective_user(request)
        session = session_manager.create_session(
            session_id=sid,
            name=name or "",
            endpoint_url=endpoint_url or "",
            model=model_to_use,
            rag=str(rag).lower() == "true" if rag else False,
            owner=user,
            cwd=cwd or None,
            endpoint_id=endpoint_id.strip() if endpoint_id else None,
            is_incognito=is_incognito,
        )
        if scope_note_id:
            from core.note_agent_scope import set_session_note_scope
            _db = SessionLocal()
            try:
                set_session_note_scope(_db, sid, scope_note_id, scope_focus_task)
            except Exception:
                # A chat that cannot carry its note's scope must not run
                # unscoped: drop it and fail the request.
                _db.rollback()
                try:
                    session_manager.delete_session(sid)
                except Exception:
                    logger.exception("Could not remove session %s after its note scope failed", sid)
                raise HTTPException(500, "Could not start an agent chat for this note")
            finally:
                _db.close()
        # Set auth headers for custom API-key endpoints
        resolved_key = request_api_key
        resolved_base = endpoint_url
        if not resolved_key and endpoint_api_key:
            resolved_key = endpoint_api_key
            resolved_base = endpoint_base_url
        from src.chatgpt_subscription import is_chatgpt_subscription_base
        if resolved_key and not is_chatgpt_subscription_base(endpoint_url):
            from src.endpoint_resolver import build_headers
            session.headers = build_headers(resolved_key, resolved_base)
            _persist_session_headers(sid, session.headers)
        # Fire webhook (sync-safe)
        if webhook_manager:
            webhook_manager.fire_and_forget("session.created", {
                "session_id": sid, "name": session.name, "model": model_to_use,
            })
        # Fire event for automation tasks
        from src.event_bus import fire_event
        fire_event("session_created", user)
        return SessionResponse(
            id=sid,
            name=session.name,
            model=model_to_use,
            rag=str(rag).lower() == "true" if rag else False,
            archived=False,
            cwd=session.cwd,
            is_incognito=is_incognito,
        )    
    @router.patch("/session/{sid}")
    def rename_session(
        request: Request, sid: str,
        name: str = Form(None), folder: str = Form(None),
        model: str = Form(None), endpoint_url: str = Form(None),
        endpoint_id: str = Form(None),
        cwd: str = Form(None),
    ):
        _verify_session_owner(request, sid)
        try:
            session = session_manager.get_session(sid)
        except KeyError:
            raise HTTPException(404, f"Session {sid} not found")
        result = {"id": sid}
        if name is not None:
            session_manager.update_session_name(sid, name)
            result["name"] = name
        # Update folder assignment
        if folder is not None:
            db = SessionLocal()
            try:
                db_session = db.query(DbSession).filter(DbSession.id == sid).first()
                if db_session:
                    db_session.folder = folder if folder else None
                    db_session.updated_at = utcnow_naive()
                    db.commit()
                    result["folder"] = folder if folder else None
            finally:
                db.close()
        if cwd is not None:
            clean_cwd = cwd.strip() or None
            db = SessionLocal()
            try:
                db_session = db.query(DbSession).filter(DbSession.id == sid).first()
                if db_session:
                    db_session.cwd = clean_cwd
                    db_session.updated_at = utcnow_naive()
                    db.commit()
                    session.cwd = clean_cwd
                    result["cwd"] = clean_cwd
            finally:
                db.close()
        # Switch model/endpoint mid-session
        if model is not None and endpoint_url is not None:
            user = effective_user(request)
            _reject_raw_endpoint_url_for_non_admin(request, user, endpoint_id, endpoint_url)
            endpoint_api_key = ""
            endpoint_base_url = ""
            if endpoint_id:
                from core.database import ModelEndpoint
                from src.auth_helpers import owner_filter
                from src.endpoint_resolver import build_chat_url, normalize_base
                _db = SessionLocal()
                try:
                    q = _db.query(ModelEndpoint).filter(
                        ModelEndpoint.id == endpoint_id,
                        ModelEndpoint.is_enabled == True,
                    )
                    if user:
                        q = owner_filter(q, ModelEndpoint, user)
                    ep = q.first()
                    if not ep:
                        raise HTTPException(400, "Model endpoint no longer exists")
                    endpoint_base_url = ep.base_url or ""
                    endpoint_api_key = ep.api_key or ""
                    endpoint_url = build_chat_url(normalize_base(endpoint_base_url))
                finally:
                    _db.close()
            previous_url = session.endpoint_url
            session.model = model
            session.endpoint_url = endpoint_url
            # A registered endpoint id pins the exact route; a raw URL switch
            # (admin only) clears any previous binding.
            session.endpoint_id = (endpoint_id or "").strip() or (
                getattr(session, "endpoint_id", None) if endpoint_url == previous_url else None
            )
            # Update auth headers from the endpoint's stored API key
            if endpoint_api_key:
                from src.endpoint_resolver import build_headers
                session.headers = build_headers(endpoint_api_key, endpoint_base_url)
            else:
                session.headers = {}
            if getattr(session, "thinking_mode", "").startswith("effort:"):
                current_effort = session.thinking_mode[7:]
                from src.chatgpt_subscription import get_chatgpt_model_metadata
                meta = get_chatgpt_model_metadata(model)
                if not meta or current_effort not in [lvl.lower() for lvl in meta.get("supported_reasoning_levels", [])]:
                    session.thinking_mode = "off"
            elif getattr(session, "thinking_mode", "") in {"on", "off"}:
                from src.model_profiles import supports_user_thinking_toggle
                if not supports_user_thinking_toggle(model):
                    session.thinking_mode = "off"
            # Persist to DB
            db = SessionLocal()
            try:
                db_session = db.query(DbSession).filter(DbSession.id == sid).first()
                if db_session:
                    db_session.model = model
                    db_session.endpoint_url = endpoint_url
                    db_session.endpoint_id = session.endpoint_id
                    db_session.headers = session.headers or {}
                    db_session.thinking_mode = getattr(session, "thinking_mode", "off") or "off"
                    db_session.updated_at = utcnow_naive()
                    db.commit()
            finally:
                db.close()
            result["model"] = model
            result["endpoint_url"] = endpoint_url
        return result
    
    @router.post("/session/{sid}/inject_messages")
    async def inject_messages(request: Request, sid: str):
        """Bulk-inject messages into a session's history (for group chat sync)."""
        _verify_session_owner(request, sid)
        try:
            sess = session_manager.get_session(sid)
        except KeyError:
            raise HTTPException(404, f"Session {sid} not found")
        body = await request.json()
        messages = body.get("messages", [])
        from core.models import ChatMessage
        owner = effective_user(request)
        try:
            for message in messages:
                missing_id = reserve_message_upload_references(
                    upload_handler,
                    owner,
                    message.get("content"),
                    message.get("metadata"),
                )
                if missing_id:
                    raise HTTPException(
                        409,
                        f"Referenced upload is no longer available: {missing_id}",
                    )
        except (AttributeError, TypeError, ValueError) as exc:
            raise HTTPException(400, "Invalid message attachment metadata") from exc
        for m in messages:
            if is_cancelled_placeholder(m) and sess.history and is_stopped_record(sess.history[-1]):
                continue  # the server already recorded this Stop
            sess.add_message(ChatMessage(
                m["role"],
                m["content"],
                metadata=sanitize_client_message_metadata(m.get("metadata")),
            ))
        session_manager.save_sessions()
        return {"ok": True, "count": len(messages)}

    @router.post("/session/{sid}/delete")
    def delete_session_beacon(request: Request, sid: str):
        """Delete session via POST (for navigator.sendBeacon on page close)."""
        return delete_session(request, sid)

    @router.post("/sessions/bulk-delete")
    async def bulk_delete_sessions(request: Request):
        """Delete multiple sessions (for compare cleanup via sendBeacon)."""
        from core.database import ChatMessage as _CM
        try:
            body = await request.json()
            ids = body.get("ids", [])
        except Exception:
            ids = []
        deleted_count = 0
        for sid in ids:
            try:
                _verify_session_owner(request, sid, session_manager)
                
                # Enforce "starred" protection consistent with single-session delete
                db = SessionLocal()
                try:
                    db_sess = db.query(DbSession).filter(DbSession.id == sid).first()
                    if db_sess and db_sess.is_important:
                        continue
                finally:
                    db.close()

                if session_manager.delete_session(sid):
                    from routes.chat_helpers import remove_session_sft_trace_rows
                    remove_session_sft_trace_rows(effective_user(request), sid)
                    deleted_count += 1
            except Exception:
                pass
        return {"deleted": deleted_count}

    @router.get("/session/{sid}/deletion-info")
    def session_deletion_info(request: Request, sid: str):
        _verify_session_owner(request, sid, session_manager)
        from src.session_image_cleanup import session_gallery_images
        db = SessionLocal()
        try:
            count = session_gallery_images(db, sid).filter(GalleryImage.is_active.is_(True)).count()
            return {"image_count": count}
        finally:
            db.close()

    @router.delete("/session/{sid}")
    def delete_session(request: Request, sid: str, delete_images: bool = False):
        """Permanently delete a session and all its messages."""
        _verify_session_owner(request, sid, session_manager)
        try:
            # Block deletion of starred/favorited sessions
            db = SessionLocal()
            try:
                db_sess = db.query(DbSession).filter(DbSession.id == sid).first()
                if db_sess and db_sess.is_important:
                    raise HTTPException(
                        status_code=403,
                        detail={"error": "SESSION_STARRED", "message": "Unstar the session before deleting it"}
                    )
            finally:
                db.close()

            # Delete the session and all its messages
            if (session_manager.delete_session(sid, delete_images=True) if delete_images
                    else session_manager.delete_session(sid)):
                from routes.chat_helpers import remove_session_sft_trace_rows
                remove_session_sft_trace_rows(effective_user(request), sid)
                return {"status": "deleted"}
            else:
                raise HTTPException(404, "Session not found")
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error deleting session {sid}: {e}")
            raise HTTPException(
                status_code=500,
                detail={
                    "error": "SESSION_DELETE_ERROR",
                    "message": "Failed to delete session"
                }
            )
    
    @router.delete("/sessions/all")
    def delete_all_sessions(request: Request, delete_images: bool = False):
        """Admin only: permanently delete ALL sessions and their messages."""
        from core.middleware import require_admin
        require_admin(request)

        db = SessionLocal()
        try:
            from core.database import ChatMessage as DbChatMessage
            from src.cleanup_service import delete_all_session_rows
            session_ids = [row[0] for row in db.query(DbSession.id).all()]
            count = db.query(DbSession).count()
            image_ids: set[str] = set()
            filenames: set[str] = set()
            for sid in session_ids:
                ids, names = session_image_refs(db, sid)
                image_ids.update(ids)
                filenames.update(names)
            image_query = db.query(GalleryImage).filter(GalleryImage.session_id.in_(session_ids)) if session_ids else db.query(GalleryImage).filter(False)
            if image_ids or filenames:
                from sqlalchemy import or_
                clauses = []
                if session_ids:
                    clauses.append(GalleryImage.session_id.in_(session_ids))
                if image_ids:
                    clauses.append(GalleryImage.id.in_(list(image_ids)))
                if filenames:
                    clauses.append(GalleryImage.filename.in_(list(filenames)))
                image_query = db.query(GalleryImage).filter(or_(*clauses))
            images = image_query.all() if delete_images else []
            removed_images = 0
            for img in images:
                img.is_active = False
                if img.filename:
                    path = _generated_image_path_for_cleanup(img.filename)
                    if path and path.exists():
                        try:
                            path.unlink()
                        except Exception as exc:
                            logger.warning("Could not remove generated image %s during all-session delete: %s", img.filename, exc)
                    if path:
                        invalidate_generated_image_thumbnails(path)
                removed_images += 1
            db.query(GalleryImage).filter(GalleryImage.session_id.in_(session_ids)).update(
                {GalleryImage.session_id: None}, synchronize_session=False
            )
            db.query(DbChatMessage).delete()
            deleted_sessions = delete_all_session_rows(db, DbSession, session_manager)
            db.commit()
            session_manager.sessions.clear()
            for deleted_id, deleted_owner in deleted_sessions:
                session_manager._session_deleted(deleted_owner, deleted_id)
            logger.info(f"Admin deleted all {count} sessions and {removed_images} linked images")
            return {"status": "deleted", "count": count, "images_deleted": removed_images}
        except Exception as e:
            db.rollback()
            logger.error(f"Error deleting all sessions: {e}")
            raise HTTPException(500, "Failed to delete sessions")
        finally:
            db.close()

    @router.post("/session/{sid}/archive")
    def archive_session(request: Request, sid: str):
        """Archive a session, keeping its data but removing it from active sessions."""
        _verify_session_owner(request, sid)
        try:
            # First check if session exists
            session_manager.get_session(sid)
            
            # Archive the session
            db = SessionLocal()
            try:
                db_session = db.query(DbSession).filter(DbSession.id == sid).first()
                if db_session:
                    db_session.archived = True
                    db_session.updated_at = utcnow_naive()
                    db.commit()
                    
                    # Update in memory if it exists
                    if sid in session_manager.sessions:
                        session_manager.sessions[sid].archived = True
                        
                    logger.info(f"Archived session {sid}")
                    return {"status": "archived"}
                else:
                    raise HTTPException(404, f"Session {sid} not found")
                    
            except HTTPException:
                raise
            except Exception as e:
                db.rollback()
                logger.error(f"Error archiving session {sid}: {e}")
                raise HTTPException(500, "Failed to archive session")
            finally:
                db.close()

        except KeyError:
            raise HTTPException(404, f"Session '{sid}' not found")
    
    @router.post("/session/{sid}/unarchive")
    def unarchive_session(request: Request, sid: str):
        """Restore an archived session back to the active session list."""
        _verify_session_owner(request, sid)
        db = SessionLocal()
        try:
            db_session = db.query(DbSession).filter(DbSession.id == sid).first()
            if not db_session:
                raise HTTPException(404, f"Session {sid} not found")
            db_session.archived = False
            db_session.updated_at = utcnow_naive()
            db.commit()
            # Reload into session manager so it appears in the active list
            try:
                if sid in session_manager.sessions:
                    session_manager.sessions[sid].archived = False
                else:
                    session_manager._load_session_from_db(sid)
            except Exception:
                pass  # Non-fatal — session will load on next access
            return {"status": "unarchived"}
        except HTTPException:
            raise
        except Exception as e:
            db.rollback()
            logger.error(f"Error unarchiving session {sid}: {e}")
            raise HTTPException(500, "Failed to unarchive session")
        finally:
            db.close()

    @router.get("/sessions/archived")
    def list_archived_sessions(request: Request, search: str = "", offset: int = 0, limit: int = 20, sort: str = "recent", model: str = ""):
        """List archived sessions for the archive browser."""
        user = effective_user(request)
        db = SessionLocal()
        try:
            q = db.query(DbSession).filter(DbSession.archived == True)
            if not user:
                raise HTTPException(403, "Authentication required")
            q = q.filter(DbSession.owner == user)
            if search:
                safe_search = search.replace('%', r'\%').replace('_', r'\_')
                q = q.filter(DbSession.name.ilike(f"%{safe_search}%", escape='\\'))
            if model:
                # Contains match (mirrors the name filter above). The old
                # f"%{model}" was a SUFFIX-only match, so filtering by "gpt-4"
                # dropped "gpt-4o" and over-matched on shared suffixes; it also
                # left LIKE wildcards in the user value unescaped.
                safe_model = model.replace('%', r'\%').replace('_', r'\_')
                q = q.filter(DbSession.model.ilike(f"%{safe_model}%", escape='\\'))
            total = q.count()
            sort_map = {
                "recent": DbSession.updated_at.desc(),
                "oldest": DbSession.updated_at.asc(),
                "most-messages": DbSession.message_count.desc().nulls_last(),
                "alpha": DbSession.name.asc(),
            }
            order = sort_map.get(sort, DbSession.updated_at.desc())
            rows = q.order_by(order).offset(offset).limit(limit).all()
            sessions = []
            for s in rows:
                sessions.append({
                    "id": s.id,
                    "name": s.name,
                    "model": s.model,
                    "thinking_mode": s.thinking_mode or "off",
                    "message_count": s.message_count or 0,
                    "created_at": s.created_at.isoformat() if s.created_at else None,
                    "updated_at": s.updated_at.isoformat() if s.updated_at else None,
                    "is_important": s.is_important,
                })
            return {"sessions": sessions, "total": total}
        finally:
            db.close()

    @router.get("/session/{sid}/export")
    def export_session(request: Request, sid: str, fmt: str = "md", filename: str = ""):
        """Export conversation history as a downloadable file.

        Supported formats: md (markdown), txt (plain text), json, html
        """
        _verify_session_owner(request, sid)
        try:
            session = session_manager.get_session(sid)
        except KeyError:
            raise HTTPException(404, f"Session {sid} not found")

        safe_name = re.sub(r'[^\w\-_]', '_', session.name)
        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        filename = _sanitize_export_filename(filename)

        if fmt == "json":
            import json as _json
            data = {
                "name": session.name,
                "model": session.model,
                "exported": datetime.now().isoformat(),
                "messages": [{"role": m.role, "content": shown_content(m.content, m.metadata)} for m in session.history],
            }
            out_name = filename or f"conversation_{safe_name}_{timestamp}.json"
            return Response(
                content=_json.dumps(data, indent=2, ensure_ascii=False),
                media_type="application/json",
                headers={"Content-Disposition": f"attachment; filename={out_name}"},
            )

        if fmt == "txt":
            lines = []
            for m in session.history:
                lines.append(f"[{m.role.upper()}]")
                lines.append(_content_to_text(shown_content(m.content, m.metadata)))
                lines.append("")
            out_name = filename or f"conversation_{safe_name}_{timestamp}.txt"
            return Response(
                content="\n".join(lines),
                media_type="text/plain",
                headers={"Content-Disposition": f"attachment; filename={out_name}"},
            )

        if fmt == "html":
            safe_title = html.escape(session.name or "")
            html_parts = [
                "<!DOCTYPE html><html><head>",
                f"<meta charset='utf-8'><title>{safe_title}</title>",
                "<style>body{font-family:monospace;max-width:800px;margin:2rem auto;padding:0 1rem;background:#111;color:#ddd}",
                ".msg{margin:1rem 0;padding:0.8rem;border-radius:6px;border:1px solid #333}",
                ".user{background:#1a1a2e}.ai{background:#1a2e1a}",
                ".role{font-weight:bold;margin-bottom:0.4rem;opacity:0.7;text-transform:uppercase;font-size:0.85em}",
                "pre{background:#000;padding:0.5rem;border-radius:4px;overflow-x:auto}</style></head><body>",
                f"<h1>{safe_title}</h1>",
            ]
            for m in session.history:
                cls = "user" if m.role == "user" else "ai"
                content = _content_to_text(shown_content(m.content, m.metadata)).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                content = content.replace("\n", "<br>")
                html_parts.append(f'<div class="msg {cls}"><div class="role">{m.role}</div>{content}</div>')
            html_parts.append("</body></html>")
            out_name = filename or f"conversation_{safe_name}_{timestamp}.html"
            return Response(
                content="\n".join(html_parts),
                media_type="text/html",
                headers={"Content-Disposition": f"attachment; filename={out_name}"},
            )

        # Default: markdown
        markdown_lines = []
        markdown_lines.append(f"# Conversation: {session.name}")
        markdown_lines.append(f"*Exported on: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}*")
        markdown_lines.append(f"*Model: {session.model}*")
        markdown_lines.append("\n---\n")
        for message in session.history:
            role = message.role.upper()
            content = _content_to_text(shown_content(message.content, message.metadata))
            markdown_lines.append(f"### {role}")
            markdown_lines.append(f"{content}\n")
            markdown_lines.append("---\n")
        if len(markdown_lines) > 3:
            markdown_lines.pop()
        out_name = filename or f"conversation_{safe_name}_{timestamp}.md"
        return Response(
            content="\n".join(markdown_lines),
            media_type="text/markdown",
            headers={"Content-Disposition": f"attachment; filename={out_name}"},
        )
    
    @router.post("/sessions/save")
    def sessions_save_now(request: Request):
        user = effective_user(request)
        if not user:
            raise HTTPException(401, "Not authenticated")
        session_manager.save_sessions()
        return {"ok": True, "path": SESSIONS_FILE}
    
    @router.post("/session/openai")
    def create_session_openai(
        request: Request,
        name: str = Form("New Chat (OpenAI)"),
        model: str = Form("gpt-4o"),
        rag: str = Form(None)
    ):
        if is_delegated_credential(request):
            raise HTTPException(403, "This session type requires an interactive session")
        if not OPENAI_API_KEY:
            raise HTTPException(400, "Server missing OPENAI_API_KEY")
        sid = str(uuid.uuid4())
        user = effective_user(request)
        session = session_manager.create_session(
            session_id=sid,
            name="",
            endpoint_url="https://api.openai.com/v1/chat/completions",
            model=model,
            rag=str(rag).lower() == "true",
            owner=user,
        )
        session.headers = {"Authorization": f"Bearer {OPENAI_API_KEY}"}
        session_manager.save_sessions()
        from src.event_bus import fire_event
        fire_event("session_created", user)
        return {"id": sid, "name": "", "model": model}
    
    @router.post("/session/{session_id}/important")
    async def mark_session_important(request: Request, session_id: str, important: bool = Form(True)):
        """Mark a session as important to protect it from automatic cleanup."""
        _verify_session_owner(request, session_id)
        try:
            # Validate session exists
            session_manager.get_session(session_id)

            # Update in database
            db = SessionLocal()
            try:
                db_session = db.query(DbSession).filter(DbSession.id == session_id).first()
                if db_session:
                    db_session.is_important = important
                    db_session.updated_at = utcnow_naive()
                    db.commit()

                    # Update in memory if it exists
                    if session_id in session_manager.sessions:
                        session_manager.sessions[session_id].is_important = important

                    return {"status": "success", "is_important": important}
                else:
                    raise HTTPException(404, f"Session {session_id} not found")

            except HTTPException:
                raise
            except Exception as e:
                db.rollback()
                logger.error(f"Error updating session {session_id} importance: {e}")
                raise HTTPException(500, "Failed to update session importance")
            finally:
                db.close()

        except KeyError:
            raise HTTPException(404, f"Session {session_id} not found")

    @router.post("/session/{session_id}/compact")
    async def compact_session(request: Request, session_id: str):
        """Summarize older messages into one compacted history entry."""
        from core.session_manager import HistoryConflictError
        from src.context_compactor import SELF_SUMMARY_SYSTEM_PROMPT
        from src.endpoint_resolver import resolve_endpoint
        from src.llm_core import llm_call_async
        from src.utility_effort import effort_for_call

        _verify_session_owner(request, session_id)

        # Phase 1: check active runs and capture RAM history alongside its DB revision.
        _reject_compact_during_active_run(session_id)
        try:
            session = session_manager.get_session(session_id)
            history = list(session.history or [])
            if hasattr(session_manager, "capture_history_revision"):
                snapshot_revision = session_manager.capture_history_revision(
                    session_id, history
                )
            else:
                snapshot_revision = None
        except KeyError:
            raise HTTPException(404, f"Session {session_id} not found")
        except HistoryConflictError:
            raise HTTPException(409, "Session history changed during compaction; please retry")

        if len(history) < 6:
            raise HTTPException(400, "Not enough messages to compact")

        # Keep a small recent tail verbatim. The prior half-chat/20-message
        # tail made manual compaction look like it did nothing on normal chats.
        recent_keep = min(8, max(4, len(history) // 4))
        older = history[:-recent_keep]
        recent = history[-recent_keep:]
        if not older:
            raise HTTPException(400, "Nothing old enough to compact")

        owner = getattr(session, "owner", None) or effective_user(request)
        url, model, headers = resolve_endpoint(
            "utility",
            fallback_url=getattr(session, "endpoint_url", None),
            fallback_model=getattr(session, "model", None),
            fallback_headers=getattr(session, "headers", None),
            owner=owner,
        )
        if not url or not model:
            if session.model:
                from src.model_policy import require_model_allowed_for_owner
                require_model_allowed_for_owner(owner, session.model)
            url, model, headers = session.endpoint_url, session.model, session.headers
        if not url or not model:
            raise HTTPException(400, "No model configured for compaction")

        prior_compactions = sum(
            1 for m in history
            if _message_metadata(m).get("compacted") or "[Conversation summary" in _message_text(m)
        )
        prompt = SELF_SUMMARY_SYSTEM_PROMPT.replace(
            "{count}", str(len(older))
        ).replace(
            "{n}", str(prior_compactions + 1)
        )
        convo_text = "\n".join(
            f"{_message_role(m).upper()}: {_message_text(m)[:2000]}"
            for m in older
        )
        reasoning_effort = effort_for_call(url, model, owner, session)

        # Phase 2: generate the compaction summary outside any DB transaction.
        try:
            summary = await llm_call_async(
                url,
                model,
                [{"role": "system", "content": prompt}, {"role": "user", "content": convo_text}],
                temperature=0.2,
                max_tokens=1024,
                headers=headers,
                timeout=60,
                reasoning_effort=reasoning_effort,
            )
        except Exception as e:
            logger.error("Manual compaction failed: %s", e)
            raise HTTPException(500, "Compaction failed")

        summary_msg = ChatMessage(
            role="system",
            content=f"[Conversation summary]\n{summary}",
            metadata={
                "compacted": True,
                "summarized_count": len(older),
                "timestamp": utcnow_naive().isoformat(),
            },
        )
        new_history = [summary_msg] + recent

        # Phase 3: re-check active runs and atomically replace iff DB revision still matches.
        _reject_compact_during_active_run(session_id)
        try:
            if snapshot_revision is not None:
                replaced = session_manager.replace_messages(
                    session_id,
                    new_history,
                    expected_revision=snapshot_revision,
                )
            else:
                replaced = session_manager.replace_messages(session_id, new_history)
        except KeyError:
            raise HTTPException(404, f"Session {session_id} not found")
        except HistoryConflictError:
            raise HTTPException(409, "Session history changed during compaction; please retry")
        if not replaced:
            raise HTTPException(500, "Failed to save compacted history")

        # Rough token estimate of the compacted history so clients can
        # refresh their context-pressure display without waiting for the
        # next turn's metrics event.
        context_tokens_estimate = sum(
            len(_message_text(m) or "") // 4 + 8 for m in new_history
        )

        return {
            "ok": True,
            "summarized": len(older),
            "kept": len(recent),
            "message_count": len(new_history),
            "context_tokens_estimate": context_tokens_estimate,
        }

    @router.post("/sessions/auto-sort")
    def auto_sort_sessions(request: Request, skip_llm: bool = False):
        """Use AI to categorize all sessions into folders.

        Phase 1 deletes empty/Incognito sessions and Phase 2 asks the LLM
        to assign folders. When `skip_llm=true` the endpoint returns
        after Phase 1 — used by the "Tidy (no AI)" UI affordance so
        users can clean junk without spending tokens.
        """
        from src.llm_core import llm_call, llm_call_with_fallback
        from src.utility_effort import effort_for_call
        from sqlalchemy import func as _sa_func
        user = effective_user(request)
        clean_user = (user or "").strip().lower() or None
        single_user_mode = clean_user is None and _auth_disabled()

        def _apply_owner_scope(query):
            if clean_user is not None:
                return query.filter(
                    DbSession.owner.isnot(None),
                    _sa_func.lower(_sa_func.trim(DbSession.owner)) == clean_user,
                )
            if single_user_mode:
                return query.filter(DbSession.owner.is_(None))
            return query.filter(DbSession.id.is_(None))

        def _in_owner_scope(sess_obj) -> bool:
            sess_owner = getattr(sess_obj, "owner", None)
            if clean_user is not None:
                return sess_owner is not None and str(sess_owner).strip().lower() == clean_user
            if single_user_mode:
                return sess_owner is None
            return False

        def _scoped_sessions(allowed_ids=None):
            raw_sessions = session_manager.get_sessions_for_user(None)
            scoped = {}
            for sid, s in raw_sessions.items():
                if allowed_ids is not None and sid not in allowed_ids:
                    continue
                if hasattr(s, "owner"):
                    if not _in_owner_scope(s):
                        continue
                elif allowed_ids is None:
                    continue
                scoped[sid] = s
            return scoped

        # Saved conversations are never disposable based on their title or prompt.
        from core.database import ChatMessage as DbMsg
        from src.incognito_cleanup import (
            _CLEANUP_LOCK,
            delete_session_rows_in_tx,
            finalize_deleted_sessions,
            is_session_live,
        )
        deleted_empty = 0
        deleted_throwaway = 0
        deleted_pairs = []
        files_to_unlink = []
        folder_map = {}
        with _CLEANUP_LOCK:
            db = SessionLocal()
            try:
                rows_q = _apply_owner_scope(
                    db.query(DbSession).filter(DbSession.archived == False)
                )
                rows = rows_q.limit(2000).all()
                folder_map = {r.id: r.folder for r in rows}
                _counts = dict(
                    db.query(DbMsg.session_id, _sa_func.count(DbMsg.id))
                    .group_by(DbMsg.session_id)
                    .all()
                )
                cleanup_now = utcnow_naive()
                eligible_incognito = []
                eligible_empty = []
                for row in rows:
                    if getattr(row, 'is_important', False):
                        continue
                    if is_session_live(row.id):
                        continue
                    if is_session_recently_active(row, now=cleanup_now):
                        continue
                    if bool(getattr(row, 'is_incognito', False)):
                        eligible_incognito.append(row)
                        continue
                    msg_count = _counts.get(row.id, 0)
                    if msg_count == 0:
                        eligible_empty.append(row)

                if eligible_incognito:
                    inc_pairs, inc_files = delete_session_rows_in_tx(
                        db,
                        eligible_incognito,
                        delete_images=True,
                        require_incognito=True,
                    )
                    deleted_throwaway = len(inc_pairs)
                    deleted_pairs.extend(inc_pairs)
                    files_to_unlink.extend(inc_files)
                if eligible_empty:
                    emp_pairs, emp_files = delete_session_rows_in_tx(
                        db,
                        eligible_empty,
                        delete_images=False,
                        require_incognito=False,
                    )
                    deleted_empty = len(emp_pairs)
                    deleted_pairs.extend(emp_pairs)
                    files_to_unlink.extend(emp_files)
                if deleted_pairs:
                    db.commit()
            except Exception:
                db.rollback()
                raise
            finally:
                db.close()

        if deleted_pairs:
            deleted_images = finalize_deleted_sessions(
                deleted_pairs,
                files_to_unlink,
                session_manager=session_manager,
            )
            logger.info(
                "auto_sort_cleanup: owner_scoped=%s deleted_empty=%d deleted_incognito=%d deleted_images=%d",
                bool(user),
                deleted_empty,
                deleted_throwaway,
                deleted_images,
            )

        # Short-circuit when the caller only wanted the cleanup phase
        # (the "Tidy (no AI)" path). Shape mirrors the post-Phase-1
        # branch below so the frontend can render the same toast.
        if skip_llm:
            return {
                "status": "ok",
                "updated": 0,
                "folders": [],
                "deleted_empty": deleted_empty,
                "deleted_throwaway": deleted_throwaway,
                "unfiled_remaining": 0,
                "skipped_llm": True,
            }

        surviving_ids = set(folder_map.keys()) - {sid for sid, _ in deleted_pairs}
        user_sessions = _scoped_sessions(allowed_ids=surviving_ids)

        # Tidy works in batches: only sessions that don't already have a
        # folder, capped at TIDY_BATCH_SIZE (most recent first). Sending
        # all 100+ chats to one LLM call blows the context window, makes
        # the request slow, and re-bills the same tokens every click for
        # already-sorted chats. Skipping sessions with `current_folder`
        # means each Tidy press only handles new unfiled chats.
        TIDY_BATCH_SIZE = 15
        all_candidates = []
        for s in user_sessions.values():
            if s.archived or bool(getattr(s, "is_incognito", False)):
                continue
            if folder_map.get(s.id):
                # Already in a folder — skip on this pass.
                continue
            name = s.name or "(unnamed)"
            all_candidates.append({
                "id": s.id,
                "name": name,
                "updated_at": getattr(s, "updated_at", None) or getattr(s, "created_at", None) or "",
                "current_folder": None,
            })

        # Most-recent first, then take the top N for this batch.
        all_candidates.sort(key=lambda x: x.get("updated_at") or "", reverse=True)
        unfiled_total = len(all_candidates)
        session_list = all_candidates[:TIDY_BATCH_SIZE]

        if len(session_list) < 2:
            if deleted_empty or deleted_throwaway:
                return {
                    "status": "ok",
                    "updated": 0,
                    "folders": [],
                    "deleted_empty": deleted_empty,
                    "deleted_throwaway": deleted_throwaway,
                    "unfiled_remaining": unfiled_total,
                }
            return {"status": "skipped", "reason": "No unfiled sessions to sort"}

        # Pick an endpoint — prefer admin-configured task endpoint
        from src.task_endpoint import resolve_task_endpoint, resolve_task_candidates
        url, model, headers = resolve_task_endpoint(owner=user)
        if not url:
            url, model, headers = _pick_endpoint_for_sort(owner=user)
        if not url:
            raise HTTPException(503, "No available model endpoint for auto-sort")

        # Build prompt
        names_text = "\n".join(f'  "{s["id"][:8]}": "{s["name"]}"' for s in session_list)
        prompt = (
            "You are a session organizer. Group these chat sessions into folders by topic.\n\n"
            "Rules:\n"
            "- Be aggressive about grouping — put EVERY session in a folder\n"
            "- Use short folder names (2-4 words max)\n"
            "- Use the 8-char ID prefixes exactly as given\n"
            "- Output ONLY raw JSON, no markdown fences, no explanation\n\n"
            "Required JSON format:\n"
            '{"folders": {"Folder Name": ["id_prefix1", "id_prefix2"], "Other Folder": ["id_prefix3"]}}\n\n'
            f"Sessions (id_prefix: name):\n{{\n{names_text}\n}}"
        )

        try:
            logger.info(f"Auto-sort: using model={model} at {url}")
            # 16384 (was 4096): with many chats the folder JSON is large, and a
            # reasoning model spends tokens thinking first — 4096 truncated the
            # JSON mid-output, so it never parsed ("invalid JSON for auto-sort").
            raw = llm_call_with_fallback(
                resolve_task_candidates(fallback_url=url, fallback_model=model,
                                        fallback_headers=headers, owner=user),
                [{"role": "user", "content": prompt}],
                temperature=0.3, max_tokens=16384, timeout=120,
                reasoning_effort=effort_for_call(url, model, user))
            logger.info(f"Auto-sort raw response ({len(raw)} chars): {raw[:300]}")
            # Extract JSON from response — handle markdown fences, leading text,
            # reasoning-model <think> blocks, and trailing commas.
            text = raw.strip()
            # Reasoning models emit <think>…</think> (often containing { } that
            # would derail the brace scan) before the answer — drop it first.
            text = re.sub(r'<think(?:ing)?>[\s\S]*?</think(?:ing)?>', '', text, flags=re.I).strip()

            def _loads_lenient(s):
                """Parse JSON, retrying once with trailing commas stripped."""
                if not s:
                    return None
                for cand in (s, re.sub(r',(\s*[}\]])', r'\1', s)):
                    try:
                        return json.loads(cand)
                    except json.JSONDecodeError:
                        continue
                return None

            result = _loads_lenient(text)
            # Markdown code fence
            if result is None:
                fence_match = re.search(r'```(?:json)?\s*\n?([\s\S]*?)```', text)
                if fence_match:
                    result = _loads_lenient(fence_match.group(1).strip())
            # First { … last } block
            if result is None:
                brace_start = text.find('{')
                brace_end = text.rfind('}')
                if brace_start >= 0 and brace_end > brace_start:
                    result = _loads_lenient(text[brace_start:brace_end + 1])
            if result is None:
                logger.error(f"Auto-sort: could not parse JSON from: {text[:500]}")
                raise HTTPException(502, "AI returned invalid JSON for auto-sort — the model may not follow JSON instructions; try a different utility model in Settings.")
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Auto-sort LLM call failed: {e}")
            raise HTTPException(502, f"Auto-sort failed: {str(e)}")

        folders = result.get("folders", {})
        if not folders:
            return {"status": "skipped", "reason": "AI found no groupings"}

        # Build id -> folder map
        id_prefix_map = {s["id"][:8]: s["id"] for s in session_list}
        assignments = {}
        for folder_name, ids in folders.items():
            for sid_or_prefix in ids:
                # Match by full ID or prefix
                full_id = None
                if sid_or_prefix in id_prefix_map.values():
                    full_id = sid_or_prefix
                else:
                    # Try prefix match
                    prefix = sid_or_prefix.rstrip(".").rstrip(" ")
                    if prefix in id_prefix_map:
                        full_id = id_prefix_map[prefix]
                    else:
                        # Fuzzy prefix match
                        for p, fid in id_prefix_map.items():
                            if fid.startswith(prefix) or prefix.startswith(p):
                                full_id = fid
                                break
                if full_id:
                    assignments[full_id] = folder_name

        # Apply folder assignments
        updated = 0
        db = SessionLocal()
        try:
            for sid, folder_name in assignments.items():
                db_session_q = _apply_owner_scope(
                    db.query(DbSession).filter(DbSession.id == sid)
                )
                db_session = db_session_q.first()
                if db_session:
                    db_session.folder = folder_name
                    db_session.updated_at = utcnow_naive()
                    updated += 1
            db.commit()
        except Exception as e:
            db.rollback()
            logger.error(f"Auto-sort DB update failed: {e}")
            raise HTTPException(500, "Failed to apply folder assignments")
        finally:
            db.close()

        # How many unfiled chats are left after this batch — the
        # frontend uses this to decide whether to show "Tidy more" or
        # "All sorted!" in the toast.
        unfiled_remaining_after = max(0, unfiled_total - updated)
        return {
            "status": "ok",
            "folders": list(folders.keys()),
            "updated": updated,
            "deleted_empty": deleted_empty,
            "deleted_throwaway": deleted_throwaway,
            "unfiled_remaining": unfiled_remaining_after,
        }

    @router.get("/session/{session_id}/context_info")
    async def get_context_info(
        request: Request,
        session_id: str,
        cwd: str | None = Query(default=None),
    ):
        """Get the real context length for a session's model from the endpoint."""
        _verify_session_owner(request, session_id)
        owner = effective_user(request)
        session = session_manager.get_session(session_id)
        if not session:
            raise HTTPException(404, "Session not found")
        skills = _context_info_skill_inventory(skills_manager, owner=owner)
        tools = _context_info_tool_inventory()
        # `cwd` is caller-chosen. Walking it for AGENTS.md and reporting whether
        # it exists confirms paths on the host, which /api/workspace/browse and
        # /vet reserve for admins (or single-user mode); keep that boundary here.
        from src.tool_security import owner_is_admin_or_single_user

        _host_paths_visible = owner_is_admin_or_single_user(owner)
        agents_md = _context_info_agents_md_inventory(cwd) if _host_paths_visible else []
        # Workspace visibility: lets the TUI answer "can the backend actually
        # see this directory?" (mounted vs bridge-only) without probing.
        from src.workspace_paths import backend_workspace_path, workspace_mount_pairs

        _raw_cwd = str(cwd or getattr(session, "cwd", "") or "").strip()
        _backend_cwd = backend_workspace_path(_raw_cwd)[:400] if _raw_cwd else ""
        # Server-side tool policy: non-admin owners silently lose the computer
        # tools (src/tool_security); surface that so the TUI can show it.
        try:
            from src.tool_security import blocked_tools_for_owner, delegated_credential_blocked_tools

            _blocked = blocked_tools_for_owner(owner)
            if is_delegated_credential(request):
                _blocked.update(delegated_credential_blocked_tools())
        except Exception:
            _blocked = set()
        _computer = {"bash", "python", "read_file", "write_file", "host_shell"}
        _policy = {
            "computer_tools": "restricted" if _computer & _blocked else "full",
            "reason": "API-token caller" if is_delegated_credential(request) else
                      "non-admin owner" if _blocked else "single-user or admin",
        }
        _workspace = {
            "backend_path": _backend_cwd,
            "exists_in_backend": _host_paths_visible and bool(_backend_cwd) and Path(_backend_cwd).is_dir(),
            "mount_configured": bool(workspace_mount_pairs()),
            "via_mount": bool(_raw_cwd) and backend_workspace_path(_raw_cwd) != _raw_cwd,
        }
        if not session.endpoint_url or not session.model:
            return {
                "context_length": None,
                "skills": skills,
                "tools": tools,
                "agents_md": agents_md,
                "workspace": _workspace,
                "tool_policy": _policy,
            }
        try:
            from src.model_context import get_context_length
            ctx = await asyncio.to_thread(get_context_length, session.endpoint_url, session.model)
            return {
                "context_length": ctx,
                "model": session.model,
                "skills": skills,
                "tools": tools,
                "agents_md": agents_md,
                "workspace": _workspace,
                "tool_policy": _policy,
            }
        except Exception:
            return {
                "context_length": None,
                "skills": skills,
                "tools": tools,
                "agents_md": agents_md,
                "workspace": _workspace,
                "tool_policy": _policy,
            }

    return router
