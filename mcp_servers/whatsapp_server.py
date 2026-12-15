"""
whatsapp_server.py

MCP server for the local WhatsApp bridge: list/search chats and messages,
download attachments, send messages/media, and manage drafts.
"""

from __future__ import annotations

import asyncio
import json
import mimetypes
import re
import sys
from pathlib import Path

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import Tool, TextContent

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.constants import DATA_DIR
from src.whatsapp_bridge import WhatsAppBridgeError, whatsapp_bridge

server = Server("whatsapp")

MAX_MEDIA_BYTES = 25 * 1024 * 1024


def _json(payload) -> list[TextContent]:
    return [TextContent(type="text", text=json.dumps(payload, ensure_ascii=False, default=str))]


async def _bridge(call, *args, **kwargs):
    """Run the synchronous bridge client off the MCP event loop."""
    return await asyncio.to_thread(call, *args, **kwargs)


def _safe_filename(value: str, fallback: str = "attachment") -> str:
    name = Path(str(value or "")).name
    name = re.sub(r"[^A-Za-z0-9._ -]+", "_", name).strip(" .")
    return (name or fallback)[:160]


def _downloads_dir() -> Path:
    path = Path(DATA_DIR) / "whatsapp" / "downloads"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _inside_data_dir(path: Path) -> bool:
    try:
        path.resolve().relative_to(Path(DATA_DIR).resolve())
        return True
    except (ValueError, OSError):
        return False


@server.list_tools()
async def list_tools() -> list[Tool]:
    chat_jid = {"type": "string", "description": "WhatsApp chat JID from whatsapp_list_chats."}
    return [
        Tool(
            name="whatsapp_status",
            description="Check whether the local WhatsApp account is connected.",
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="whatsapp_list_chats",
            description="List recent WhatsApp chats, optionally filtered by name or phone number.",
            inputSchema={
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
                    "offset": {"type": "integer", "minimum": 0, "default": 0},
                    "search": {"type": "string"},
                },
            },
        ),
        Tool(
            name="whatsapp_list_messages",
            description="Read messages from one WhatsApp chat in chronological order.",
            inputSchema={
                "type": "object",
                "properties": {
                    "chat_jid": chat_jid,
                    "limit": {"type": "integer", "minimum": 1, "maximum": 300, "default": 100},
                    "before": {"type": "string", "description": "Return messages older than this timestamp."},
                },
                "required": ["chat_jid"],
            },
        ),
        Tool(
            name="whatsapp_search_messages",
            description="Search WhatsApp message text, attachment filenames, and chat names.",
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
                    "offset": {"type": "integer", "minimum": 0, "default": 0},
                    "chat_jid": {"type": "string"},
                },
                "required": ["query"],
            },
        ),
        Tool(
            name="whatsapp_download_attachment",
            description=(
                "Download one WhatsApp attachment to disk and return its path, metadata, "
                "and extracted text for PDF/DOCX/XLSX/text files. Use when a message has "
                "has_media or an attachment filename the user is asking about."
            ),
            inputSchema={
                "type": "object",
                "properties": {"message_id": {"type": "string"}},
                "required": ["message_id"],
            },
        ),
        Tool(
            name="whatsapp_send_message",
            description="Send a text message to a WhatsApp chat.",
            inputSchema={
                "type": "object",
                "properties": {
                    "chat_jid": chat_jid,
                    "text": {"type": "string"},
                },
                "required": ["chat_jid", "text"],
            },
        ),
        Tool(
            name="whatsapp_send_media",
            description=(
                "Send an existing local file as a WhatsApp attachment. The path must be "
                "inside the Odysseus data directory (uploads, generated images, or "
                "whatsapp downloads)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "chat_jid": chat_jid,
                    "path": {"type": "string"},
                    "caption": {"type": "string"},
                    "ptt": {"type": "boolean", "description": "Send audio as a voice note."},
                },
                "required": ["chat_jid", "path"],
            },
        ),
        Tool(
            name="whatsapp_save_draft",
            description="Create or update a local WhatsApp draft for a chat. This does not send it.",
            inputSchema={
                "type": "object",
                "properties": {
                    "chat_jid": chat_jid,
                    "text": {"type": "string"},
                    "draft_id": {"type": "string"},
                },
                "required": ["chat_jid", "text"],
            },
        ),
        Tool(
            name="whatsapp_list_drafts",
            description="List saved WhatsApp drafts, optionally for one chat.",
            inputSchema={
                "type": "object",
                "properties": {"chat_jid": {"type": "string"}},
            },
        ),
        Tool(
            name="whatsapp_delete_draft",
            description="Delete a saved WhatsApp draft by id.",
            inputSchema={
                "type": "object",
                "properties": {"draft_id": {"type": "string"}},
                "required": ["draft_id"],
            },
        ),
    ]


@server.call_tool()
async def call_tool(name: str, arguments: dict) -> list[TextContent]:
    args = dict(arguments) if isinstance(arguments, dict) else {}
    try:
        if name == "whatsapp_status":
            return _json(await _bridge(whatsapp_bridge.status))
        if name == "whatsapp_list_chats":
            return _json(await _bridge(
                whatsapp_bridge.chats,
                limit=int(args.get("limit") or 50),
                offset=int(args.get("offset") or 0),
                search=str(args.get("search") or ""),
            ))
        if name == "whatsapp_list_messages":
            chat_jid = str(args.get("chat_jid") or "").strip()
            if not chat_jid:
                return _json({"error": "chat_jid is required"})
            return _json(await _bridge(
                whatsapp_bridge.messages,
                chat_jid,
                limit=int(args.get("limit") or 100),
                before=str(args.get("before") or ""),
            ))
        if name == "whatsapp_search_messages":
            query = str(args.get("query") or "").strip()
            if not query:
                return _json({"error": "query is required"})
            return _json(await _bridge(
                whatsapp_bridge.search,
                query,
                limit=int(args.get("limit") or 50),
                offset=int(args.get("offset") or 0),
                chat_jid=str(args.get("chat_jid") or ""),
            ))
        if name == "whatsapp_download_attachment":
            message_id = str(args.get("message_id") or "").strip()
            if not message_id:
                return _json({"error": "message_id is required"})
            content, content_type, filename = await _bridge(whatsapp_bridge.media, message_id)
            safe_name = _safe_filename(filename)
            target = _downloads_dir() / f"{_safe_filename(message_id, 'message')}_{safe_name}"
            target.write_bytes(content)
            result = {
                "path": str(target),
                "filename": safe_name,
                "size": len(content),
                "mimetype": content_type,
            }
            try:
                from src.email_attachment_text import attachment_text
                extracted = attachment_text(str(target))
                if extracted:
                    result["text"] = extracted
            except Exception as exc:
                result["text_error"] = str(exc)
            return _json(result)
        if name == "whatsapp_send_message":
            chat_jid = str(args.get("chat_jid") or "").strip()
            text = str(args.get("text") or "")
            if not chat_jid or not text.strip():
                return _json({"error": "chat_jid and text are required"})
            return _json(await _bridge(whatsapp_bridge.send_text, chat_jid, text))
        if name == "whatsapp_send_media":
            chat_jid = str(args.get("chat_jid") or "").strip()
            raw_path = str(args.get("path") or "").strip()
            if not chat_jid or not raw_path:
                return _json({"error": "chat_jid and path are required"})
            path = Path(raw_path).expanduser().resolve()
            if not _inside_data_dir(path) or not path.is_file():
                return _json({"error": "path must be an existing file inside the Odysseus data directory"})
            if path.stat().st_size > MAX_MEDIA_BYTES:
                return _json({"error": "attachment is larger than 25MB"})
            content = path.read_bytes()
            mimetype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            return _json(await _bridge(
                whatsapp_bridge.send_media,
                chat_jid,
                content,
                filename=path.name,
                mimetype=mimetype,
                caption=str(args.get("caption") or ""),
                ptt=bool(args.get("ptt")),
            ))
        if name == "whatsapp_save_draft":
            chat_jid = str(args.get("chat_jid") or "").strip()
            text = str(args.get("text") or "")
            if not chat_jid or not text.strip():
                return _json({"error": "chat_jid and text are required"})
            return _json(await _bridge(
                whatsapp_bridge.save_draft,
                chat_jid, text, draft_id=args.get("draft_id"),
            ))
        if name == "whatsapp_list_drafts":
            return _json(await _bridge(whatsapp_bridge.drafts, str(args.get("chat_jid") or "")))
        if name == "whatsapp_delete_draft":
            draft_id = str(args.get("draft_id") or "").strip()
            if not draft_id:
                return _json({"error": "draft_id is required"})
            return _json(await _bridge(whatsapp_bridge.delete_draft, draft_id))
        return _json({"error": f"Unknown tool: {name}"})
    except WhatsAppBridgeError as exc:
        return _json({"error": str(exc)})
    except Exception as exc:
        return _json({"error": str(exc)})


async def run():
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(run())
