"""One message from Telegram, answered by the normal chat route.

The request stays inside the process and carries the same limits as an API
token with the chat scope: it reaches only the user's own data, it cannot use
tools that need an administrator, and it cannot approve anything.
"""

from __future__ import annotations

import json
import logging
import re
import uuid

import httpx

from core.middleware import InProcessCredential
from src.telegram import store
from src.telegram.errors import TelegramError
from src.telegram.store import Link

logger = logging.getLogger(__name__)

OPEN_ODYSSEUS = "Part of this cannot be done from Telegram. Open this chat in Odysseus to confirm or finish it."
_LOCAL_IMAGE = re.compile(r"!\[([^\]]*)\]\(/[^)]*\)")


def _stored_chat(link: Link):
    """The chat that Telegram messages go to, if it still exists."""
    from core.database import Session, SessionLocal

    if not link.session_id:
        return None
    with SessionLocal() as db:
        return db.query(Session.id, Session.name, Session.model).filter(
            Session.id == link.session_id, Session.owner == link.owner, Session.archived.is_(False)).first()


def describe_chat(link: Link) -> str:
    chat = _stored_chat(link)
    return f"Chat: {chat.name}\nModel: {chat.model}" if chat else "Chat: the next message starts a new one"


def open_chat(session_manager, link: Link) -> str:
    """The id of the current chat. Makes one with the user's default model if needed."""
    chat = _stored_chat(link)
    if chat is not None:
        return chat.id
    from src.endpoint_resolver import resolve_endpoint

    url, model, headers = resolve_endpoint("default", owner=link.owner)
    if not url or not model:
        raise TelegramError("No default chat model is set. Choose one in Odysseus, under Settings, AI Defaults.")
    session_id = str(uuid.uuid4())
    session_manager.create_session(
        session_id=session_id, name="Telegram", endpoint_url=url, model=model, owner=link.owner, headers=headers)
    store.set_session(link, session_id)
    return session_id


def _saved_answer(session_id: str, message_id: str) -> str:
    from core.database import ChatMessage, SessionLocal

    with SessionLocal() as db:
        row = db.query(ChatMessage.content).filter(
            ChatMessage.id == message_id, ChatMessage.session_id == session_id).first()
    return row.content if row else ""


def read_answer(stream: str, saved=lambda _message_id: "") -> str:
    """The text to send for a finished chat stream.

    The saved message wins, because a check at the end can replace what was
    streamed. Errors of the model server are not passed on: they can name
    addresses and keys.
    """
    text, card, withheld, refused, failed = "", None, False, set(), False
    message_id = ""
    for line in stream.splitlines():
        if not line.startswith("data:"):
            continue
        try:
            event = json.loads(line[5:])
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if kind == "message_saved":
            message_id = str(event.get("id") or "")
        elif kind == "ask_user" and isinstance(event.get("data"), dict):
            card = event["data"]
        elif kind == "tool_output":
            tool = str(event.get("tool"))
            if event.get("blocked") or event.get("approval_required"):
                withheld = True  # Stays: another call of the same tool is another action.
            elif event.get("execution_attempted") is False:
                refused.add(tool)
            else:
                refused.discard(tool)  # A corrected second call went through.
        elif kind == "agent_step":
            text = ""
        elif event.get("thinking"):
            continue
        elif kind == "final_response":
            text = str(event.get("content") or "")
        elif isinstance(event.get("delta"), str):
            text += event["delta"]
        elif event.get("error") or kind in ("error", "agent_terminal", "chat_terminal"):
            failed = True
    text = ((saved(message_id) if message_id else "") or text).strip()
    if card and card.get("kind") == "tool_approval":
        # The card shows what would happen. Only Odysseus can show it properly.
        return OPEN_ODYSSEUS
    parts = [_LOCAL_IMAGE.sub(r"[image in Odysseus: \1]", text)]
    if card:
        parts.append("\n".join(f"- {option['label']}" for option in card.get("options") or []
                               if isinstance(option, dict) and option.get("label")))
    if withheld or refused:
        parts.append(OPEN_ODYSSEUS)
    answer = "\n\n".join(part for part in parts if part)
    if answer and not failed:
        return answer
    return "\n\n".join(filter(None, [answer, "The answer stopped with an error. Open this chat in Odysseus for details."]))


def _refused(status: int) -> str:
    if status == 429:
        return "You have reached your daily message limit."
    if status == 403:
        return "Your account may not use this model. Choose another one for this chat in Odysseus."
    return "Odysseus could not answer. Open this chat in Odysseus to check its model."


async def ask(app, link: Link, session_id: str, message: str) -> str:
    from src import agent_runs

    if agent_runs.is_active(session_id):
        return "Odysseus is still answering in this chat. Try again when it is done."
    credential = InProcessCredential(link.owner, link.owner_created)
    transport = httpx.ASGITransport(app=credential.wrap(app), client=("127.0.0.1", 0), raise_app_exceptions=False)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1", timeout=None) as client:
            response = await client.post(
                "/api/chat_stream",
                data={"message": message, "session": session_id, "mode": "agent", "allow_bash": "false"},
                headers={"X-Tz-Name": link.timezone} if link.timezone else None)
    except BaseException:
        # An unlinked account or a shutdown ends the answer too, not only the wait for it.
        agent_runs.stop(session_id, agent_runs.get_run_id(session_id))
        raise
    if not response.is_success:
        logger.warning("Telegram message was refused by the chat route (HTTP %s)", response.status_code)
        return _refused(response.status_code)
    return read_answer(response.text, lambda message_id: _saved_answer(session_id, message_id))
