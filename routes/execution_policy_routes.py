"""Owner-only routes for a chat's execution policy (Plan, Ask, Auto, YOLO).

This is the only ingress that can activate autonomy. It requires the chat's
authenticated owner on an interactive credential: internal tool loopback is
refused outright, and a bearer API token may read or end a grant but never
start one, nor take a chat out of Plan. The chosen scope (workspace, project, permissions, lifetime) is
resolved and sealed here, never taken from a later chat request.
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from src.agent_runtime.authority import require_user_approval_request
from src.agent_runtime.execution_policy import (
    AUTONOMOUS_MODES, DEFAULT_PERMISSIONS, PolicyError, PolicyMode, end_policy, session_policy, set_policy,
)
from src.auth_helpers import effective_user, is_delegated_credential, require_chat_api_token_scope

router = APIRouter(prefix="/api", tags=["execution-policy"],
                   dependencies=[Depends(require_chat_api_token_scope)])


class PolicyRequest(BaseModel):
    mode: str
    workspace: Optional[str] = None
    permissions: Optional[list[str]] = None
    lifetime_minutes: Optional[int] = Field(default=None, ge=1, le=24 * 60)
    objective: Optional[str] = Field(default="", max_length=500)


def _owner(request: Request, session_id: str) -> str:
    from routes.session_routes import _verify_session_owner

    require_user_approval_request(request)
    user = str(effective_user(request) or "")
    if not user:
        raise HTTPException(401, "Authentication required")
    _verify_session_owner(request, session_id)
    return user


def _project_id(session_id: str, owner: str) -> Optional[str]:
    from core.database import SessionLocal, engine

    if engine.dialect.name != "sqlite":
        return None
    from src.agent_runtime.project_authority import (
        Conflict, session_project_id, verify_project_membership)
    db = SessionLocal()
    try:
        raw = db.connection().connection
        project = session_project_id(raw, session_id)
        if project is not None:
            try:
                verify_project_membership(raw, owner, project, session_id)
            except Conflict as error:
                raise HTTPException(403, str(error))
        return project
    finally:
        db.close()


def _session_workspace(request: Request, session_id: str, requested: Optional[str]) -> str:
    from core.database import Session as DbSession, SessionLocal
    from routes.chat_routes import _resolve_request_workspace

    raw = (requested or "").strip()
    if not raw:
        db = SessionLocal()
        try:
            row = db.query(DbSession.cwd).filter(DbSession.id == session_id).first()
        finally:
            db.close()
        raw = str((row.cwd if row is not None else "") or "").strip()
    if not raw:
        return ""
    workspace, rejected = _resolve_request_workspace(request, raw)
    if rejected or not workspace:
        raise HTTPException(400, "The workspace is not a usable directory for this account")
    return workspace


def _public(state) -> dict:
    return state.public()


def _refuse_delegated_plan_exit(request: Request, owner: str, session_id: str) -> None:
    """Plan is the owner's read-only choice: a bearer token cannot lift it.

    A token may still tighten a chat (to Plan, or from a grant back to Ask).
    """
    if is_delegated_credential(request) and session_policy(owner, session_id).mode is PolicyMode.PLAN:
        raise HTTPException(403, "API tokens cannot take a chat out of Plan mode")


@router.get("/sessions/{session_id}/execution-policy")
async def get_execution_policy(session_id: str, request: Request):
    return _public(session_policy(_owner(request, session_id), session_id))


@router.put("/sessions/{session_id}/execution-policy")
async def put_execution_policy(session_id: str, body: PolicyRequest, request: Request):
    owner = _owner(request, session_id)
    try:
        mode = PolicyMode(str(body.mode or "").strip().lower())
    except ValueError:
        raise HTTPException(400, "mode must be plan, ask, auto or yolo")
    if is_delegated_credential(request) and mode in AUTONOMOUS_MODES:
        raise HTTPException(403, "API tokens cannot activate autonomous execution")
    if mode is not PolicyMode.PLAN:
        _refuse_delegated_plan_exit(request, owner, session_id)
    if mode not in AUTONOMOUS_MODES:
        return _public(set_policy(owner, session_id, mode))
    from routes.chat_routes import _request_privileges
    from src.tool_security import owner_is_admin_or_single_user

    permissions = body.permissions
    chosen = set(permissions) if permissions is not None else None
    privileges = _request_privileges(request, owner)
    if privileges and not privileges.get("can_use_agent", True):
        raise HTTPException(403, "Agent execution is not permitted for this account")
    workspace = _session_workspace(request, session_id, body.workspace)
    can_use_workspace = owner_is_admin_or_single_user(owner) and (privileges or {}).get("can_use_bash", True)
    if mode is PolicyMode.YOLO and chosen is None:
        chosen = DEFAULT_PERMISSIONS[mode]
        if not workspace or not can_use_workspace:
            chosen = chosen - {"workspace"}
    if chosen is None or "workspace" in chosen:
        if not can_use_workspace:
            raise HTTPException(403, "Workspace execution is not permitted for this account")
        if not workspace:
            raise HTTPException(400, "Choose a workspace for this chat before enabling autonomous execution")
    try:
        state = set_policy(
            owner, session_id, mode, workspace=workspace, project_id=_project_id(session_id, owner),
            permissions=chosen,
            lifetime_s=body.lifetime_minutes * 60 if body.lifetime_minutes is not None else None,
            objective=body.objective or "")
    except PolicyError as error:
        raise HTTPException(400, str(error))
    return _public(state)


@router.delete("/sessions/{session_id}/execution-policy")
async def revoke_execution_policy(session_id: str, request: Request):
    owner = _owner(request, session_id)
    _refuse_delegated_plan_exit(request, owner, session_id)
    return _public(end_policy(owner, session_id, status="revoked"))


@router.post("/sessions/{session_id}/execution-policy/complete")
async def complete_execution_policy(session_id: str, request: Request):
    owner = _owner(request, session_id)
    _refuse_delegated_plan_exit(request, owner, session_id)
    return _public(end_policy(owner, session_id, status="completed"))
