"""WhatsApp panel. Only the signed-in person reaches their own account here."""

from __future__ import annotations

import base64
import io

import qrcode
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from src import constants
from src.agent_runtime.authority import refuse_internal_tool_request
from src.auth_helpers import get_current_user
from src.owner_identity import acting_owner
from src.whatsapp.errors import WhatsAppError
from src.whatsapp.service import Account, service
from src.whatsapp.store import require_owner

# Types a browser shows without running anything. Everything else is a download.
INLINE_TYPES = frozenset({
    "image/png", "image/jpeg", "image/gif", "image/webp",
    "audio/ogg", "audio/mpeg", "audio/mp4", "audio/aac", "audio/wav",
    "video/mp4", "video/webm", "video/3gpp",
})


class TextBody(BaseModel):
    text: str = Field(max_length=constants.WHATSAPP_MAX_TEXT_CHARS)


class FileBody(BaseModel):
    upload_id: str
    caption: str = Field(default="", max_length=constants.WHATSAPP_MAX_TEXT_CHARS)


def request_owner(request: Request) -> str:
    """The person using the panel. API tokens and agent tools are refused."""
    refuse_internal_tool_request(request)
    return require_owner(acting_owner(get_current_user(request)))


def _qr_image(content: str) -> str:
    buffer = io.BytesIO()
    qrcode.make(content, box_size=6, border=2).save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


class _Errors:
    """Turn an expected WhatsApp problem into its HTTP answer."""

    def __enter__(self):
        return self

    def __exit__(self, _kind, error, _trace):
        if isinstance(error, WhatsAppError):
            raise HTTPException(error.status, str(error)) from error


def setup_whatsapp_routes(upload_handler) -> APIRouter:
    # These handlers are plain functions: FastAPI runs them outside the event
    # loop, where waiting for WhatsApp blocks nobody else.
    router = APIRouter(prefix="/api/whatsapp", tags=["whatsapp"])

    def account(request: Request) -> Account:
        return service.account(request_owner(request))

    @router.get("/status")
    def status(request: Request):
        with _Errors():
            result = service.status(request_owner(request))
        return {**result, "qr": _qr_image(result["qr"]) if result["qr"] else None}

    @router.post("/connect")
    def connect(request: Request):
        with _Errors():
            account(request).connect()
        return {"ok": True}

    @router.post("/disconnect")
    def disconnect(request: Request):
        with _Errors():
            owner = request_owner(request)
            service.account(owner)
            service.remove(owner)
        return {"ok": True}

    @router.get("/chats")
    def chats(request: Request, q: str = "", limit: int = 100):
        with _Errors():
            return {"chats": account(request).store.chats(query=q, limit=limit)}

    @router.get("/chats/{chat_id}/messages")
    def messages(request: Request, chat_id: int, before: int | None = None, limit: int = 50):
        with _Errors():
            store = account(request).store
            return {"chat": store.chat(chat_id), "messages": store.messages(chat_id, before=before, limit=limit)}

    @router.post("/chats/{chat_id}/read")
    def read(request: Request, chat_id: int):
        with _Errors():
            account(request).store.mark_read(chat_id)
        return {"ok": True}

    @router.post("/chats/{chat_id}/messages")
    def send_text(request: Request, chat_id: int, body: TextBody):
        with _Errors():
            return account(request).send_text(chat_id, body.text)

    @router.post("/chats/{chat_id}/files")
    def send_file(request: Request, chat_id: int, body: FileBody):
        with _Errors():
            owner = request_owner(request)
            upload = upload_handler.resolve_upload(body.upload_id, owner=owner, allow_admin=False)
            if not upload:
                raise HTTPException(404, "This file does not exist.")
            return service.account(owner).send_upload(chat_id, upload, body.caption)

    @router.get("/search")
    def search(request: Request, q: str, chat_id: int | None = None, limit: int = 50):
        with _Errors():
            return {"messages": account(request).store.search(q, chat_id=chat_id, limit=limit)}

    @router.get("/messages/{message_id}/file")
    def file(request: Request, message_id: int):
        with _Errors():
            path, info = account(request).media(message_id)
        inline = info["mimetype"] in INLINE_TYPES
        return FileResponse(
            path, filename=info["filename"],
            media_type=info["mimetype"] if inline else "application/octet-stream",
            content_disposition_type="inline" if inline else "attachment",
            headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"})

    @router.get("/drafts")
    def drafts(request: Request, chat_id: int | None = None):
        with _Errors():
            return {"drafts": account(request).store.drafts(chat_id)}

    @router.post("/chats/{chat_id}/drafts")
    def save_draft(request: Request, chat_id: int, body: TextBody):
        with _Errors():
            return account(request).store.save_draft(chat_id, body.text, by_agent=False)

    @router.delete("/drafts/{draft_id}")
    def delete_draft(request: Request, draft_id: int):
        with _Errors():
            account(request).store.delete_draft(draft_id)
        return {"ok": True}

    return router
