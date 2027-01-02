"""Telegram settings: the administrator's bot, and each user's own link to it."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from core.middleware import require_admin
from src.agent_runtime.authority import refuse_internal_tool_request
from src.auth_helpers import get_current_user
from src.owner_identity import acting_owner, auth_disabled
from src.telegram import store
from src.telegram.errors import TelegramError


class BotBody(BaseModel):
    token: str | None = None
    enabled: bool | None = None


class LinkBody(BaseModel):
    timezone: str = Field(default="", max_length=64, pattern=r"^[A-Za-z0-9_+/-]*$")


class _Errors:
    """Turn an expected problem into its HTTP answer."""

    def __enter__(self):
        return self

    def __exit__(self, _kind, error, _trace):
        if isinstance(error, TelegramError):
            raise HTTPException(error.status, str(error)) from None


def request_owner(request: Request) -> str:
    """The signed-in person. API tokens and the agent's own tools are refused."""
    refuse_internal_tool_request(request)
    return store.require_owner(acting_owner(get_current_user(request)))


def setup_telegram_routes(service, auth_manager) -> APIRouter:
    router = APIRouter(prefix="/api/telegram", tags=["telegram"])

    def require_person_admin(request: Request) -> str:
        owner = request_owner(request)
        require_admin(request)
        return owner

    def view(owner: str) -> dict:
        admin = auth_disabled() or auth_manager.is_admin(owner)
        try:
            saved, link = store.settings(), store.link_for(owner)
        except TelegramError as error:
            if not admin:
                raise
            # An administrator can still remove the bot, which replaces a damaged file.
            return {"enabled": False, "bot": "", "admin": True, "linked_as": None,
                    "has_token": True, "state": "error", "error": str(error)}
        return {
            "enabled": saved["enabled"], "bot": saved["bot"], "admin": admin,
            "linked_as": link.name if link else None,
            **({"has_token": saved["has_token"], "state": service.state, "error": service.error} if admin else {}),
        }

    @router.get("")
    async def get_telegram(request: Request):
        with _Errors():
            return view(request_owner(request))

    @router.put("")
    async def set_telegram(request: Request, body: BotBody):
        with _Errors():
            owner = require_person_admin(request)
            await service.configure(token=body.token, enabled=body.enabled)
            return view(owner)

    @router.delete("")
    async def remove_telegram(request: Request):
        with _Errors():
            owner = require_person_admin(request)
            await service.remove()
            return view(owner)

    @router.post("/link")
    async def create_link(request: Request, body: LinkBody):
        with _Errors():
            owner = request_owner(request)
            saved = store.settings()
            if not saved["enabled"]:
                raise TelegramError("Telegram is turned off on this server.", status=409)
            code, expires = store.create_code(owner, service.owner_created(owner), body.timezone)
            return {"url": f"https://t.me/{saved['bot']}?start={code}", "bot": saved["bot"],
                    "command": f"/start {code}", "expires_at": expires}

    @router.delete("/link")
    async def delete_link(request: Request):
        with _Errors():
            owner = request_owner(request)
            await service.unlink(owner)
            return view(owner)

    return router
