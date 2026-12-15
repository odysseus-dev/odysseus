"""HTTP routes for the local WhatsApp (Baileys) bridge."""

from __future__ import annotations

import asyncio
import mimetypes
import re
from pathlib import Path
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import Response

from src.auth_helpers import require_user
from src.whatsapp_bridge import WhatsAppBridgeError, whatsapp_bridge

MAX_MEDIA_BYTES = 25 * 1024 * 1024
_SAFE_NAME = re.compile(r"[^A-Za-z0-9._ ()\-]")


def _error(exc: WhatsAppBridgeError) -> HTTPException:
    text = str(exc) or "WhatsApp request failed"
    lowered = text.lower()
    if "not connected" in lowered or "not found" in lowered or "no such" in lowered:
        return HTTPException(400, text)
    return HTTPException(502, text)


def _safe_filename(name: str, fallback: str = "attachment") -> str:
    cleaned = _SAFE_NAME.sub("_", str(name or "").strip())
    return cleaned[:180] or fallback


def setup_whatsapp_routes() -> APIRouter:
    router = APIRouter(prefix="/api/whatsapp", tags=["whatsapp"])

    @router.get("/status")
    def status(owner: str = Depends(require_user)):
        try:
            return whatsapp_bridge.status()
        except WhatsAppBridgeError as exc:
            raise _error(exc) from exc

    @router.post("/connect")
    def connect(owner: str = Depends(require_user)):
        try:
            return whatsapp_bridge.connect()
        except WhatsAppBridgeError as exc:
            raise _error(exc) from exc

    @router.post("/logout")
    def logout(owner: str = Depends(require_user)):
        try:
            return whatsapp_bridge.logout()
        except WhatsAppBridgeError as exc:
            raise _error(exc) from exc

    @router.get("/chats")
    def chats(
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
        search: str = Query("", max_length=200),
        owner: str = Depends(require_user),
    ):
        try:
            return whatsapp_bridge.chats(limit=limit, offset=offset, search=search)
        except WhatsAppBridgeError as exc:
            raise _error(exc) from exc

    @router.get("/messages")
    def messages(
        chat_jid: str = Query(..., min_length=1, max_length=300),
        limit: int = Query(100, ge=1, le=300),
        before: Optional[int] = Query(None, ge=0),
        owner: str = Depends(require_user),
    ):
        try:
            return whatsapp_bridge.messages(chat_jid, limit=limit, before=before)
        except WhatsAppBridgeError as exc:
            raise _error(exc) from exc

    @router.get("/search")
    def search(
        q: str = Query(..., min_length=1, max_length=200),
        limit: int = Query(50, ge=1, le=200),
        offset: int = Query(0, ge=0),
        chat_jid: str = Query("", max_length=300),
        owner: str = Depends(require_user),
    ):
        try:
            return whatsapp_bridge.search(q, limit=limit, offset=offset, chat_jid=chat_jid)
        except WhatsAppBridgeError as exc:
            raise _error(exc) from exc

    @router.get("/media/{message_id}")
    def media(message_id: str, download: bool = Query(False), owner: str = Depends(require_user)):
        try:
            data, content_type, filename = whatsapp_bridge.media(message_id)
        except WhatsAppBridgeError as exc:
            raise _error(exc) from exc
        media_type = content_type or mimetypes.guess_type(filename)[0] or "application/octet-stream"
        disposition = "attachment" if download or not media_type.startswith(("image/", "audio/", "video/")) else "inline"
        return Response(
            content=data,
            media_type=media_type,
            headers={
                "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(_safe_filename(filename))}",
                "Cache-Control": "private, max-age=3600",
            },
        )

    @router.post("/send")
    def send(payload: dict, owner: str = Depends(require_user)):
        chat_jid = str(payload.get("chat_jid") or "").strip()
        text = str(payload.get("text") or "").strip()
        if not chat_jid or not text:
            raise HTTPException(400, "chat_jid and text are required")
        if len(text) > 20000:
            raise HTTPException(400, "Message is too long")
        try:
            return whatsapp_bridge.send_text(chat_jid, text)
        except WhatsAppBridgeError as exc:
            raise _error(exc) from exc

    @router.post("/send-media")
    async def send_media(
        chat_jid: str = Form(...),
        caption: str = Form(""),
        ptt: bool = Form(False),
        file: UploadFile = File(...),
        owner: str = Depends(require_user),
    ):
        if not chat_jid.strip():
            raise HTTPException(400, "chat_jid is required")
        data = await file.read(MAX_MEDIA_BYTES + 1)
        if len(data) > MAX_MEDIA_BYTES:
            raise HTTPException(413, "Attachment is too large (max 25 MB)")
        if not data:
            raise HTTPException(400, "Attachment is empty")
        filename = _safe_filename(file.filename or "attachment")
        mimetype = file.content_type or mimetypes.guess_type(filename)[0] or "application/octet-stream"
        try:
            return await asyncio.to_thread(
                whatsapp_bridge.send_media,
                chat_jid.strip(), data, filename, mimetype,
                caption=caption, ptt=bool(ptt),
            )
        except WhatsAppBridgeError as exc:
            raise _error(exc) from exc

    @router.get("/drafts")
    def drafts(chat_jid: str = Query("", max_length=300), owner: str = Depends(require_user)):
        try:
            return whatsapp_bridge.drafts(chat_jid=chat_jid)
        except WhatsAppBridgeError as exc:
            raise _error(exc) from exc

    @router.post("/drafts")
    def save_draft(payload: dict, owner: str = Depends(require_user)):
        chat_jid = str(payload.get("chat_jid") or "").strip()
        text = str(payload.get("text") or "")
        draft_id = str(payload.get("id") or "").strip()
        if not chat_jid:
            raise HTTPException(400, "chat_jid is required")
        if len(text) > 20000:
            raise HTTPException(400, "Draft is too long")
        try:
            return whatsapp_bridge.save_draft(chat_jid, text, draft_id=draft_id)
        except WhatsAppBridgeError as exc:
            raise _error(exc) from exc

    @router.delete("/drafts/{draft_id}")
    def delete_draft(draft_id: str, owner: str = Depends(require_user)):
        try:
            return whatsapp_bridge.delete_draft(draft_id)
        except WhatsAppBridgeError as exc:
            raise _error(exc) from exc

    return router
