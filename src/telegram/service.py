"""The Telegram bot of this server: one loop that fetches messages and answers them.

Only private messages of linked accounts reach a model, and each one runs as
the user who linked that account.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections import deque

from src import constants, shutdown
from src.owner_identity import DEFAULT_LOCAL_OWNER, DEFAULT_LOCAL_OWNER_LABEL, auth_disabled
from src.telegram import store, turn
from src.telegram.api import BotApi, require_token
from src.telegram.errors import TelegramError
from src.telegram.store import Link

logger = logging.getLogger(__name__)

MAX_WAITING = 3
MAX_PARALLEL_ANSWERS = 4
MAX_PARTS = 10
MAX_REPLIES = 5  # Direct replies waiting for one linked person.
MAX_STRANGERS = 20  # Unlinked people who can get a reply at the same time.
ANSWER_SECONDS = 30 * 60
PART_UNITS = 4000  # Telegram allows 4096 UTF-16 units.
TYPING_SECONDS = 4.5  # Telegram shows "typing" for five seconds.

HELP = (
    "Send a message and your Odysseus answers here.\n\n"
    "/new - start a new chat\n"
    "/status - show the linked account, chat and model\n"
    "/unlink - disconnect this Telegram account\n"
    "/help - show this text\n\n"
    "Only text works. Calendar, email, files, commands and anything that needs your "
    "confirmation have to be done in Odysseus."
)
NOT_LINKED = (
    "This is a private Odysseus bot. To use it, sign in to Odysseus, open Settings, Integrations, "
    "and choose Link Telegram."
)


def split_text(text: str, limit: int = PART_UNITS) -> list[str]:
    """Cut an answer into messages. Telegram counts UTF-16 units, so an emoji is two."""
    parts = []
    text = text.strip()
    while text:
        units = end = 0
        while end < len(text) and units + (2 if ord(text[end]) > 0xFFFF else 1) <= limit:
            units += 2 if ord(text[end]) > 0xFFFF else 1
            end += 1
        if end < len(text):
            cut = max(text.rfind("\n", 0, end), text.rfind(" ", 0, end))
            end = cut if cut > end // 2 else end
        parts.append(text[:end].rstrip())
        text = text[end:].lstrip()
    return parts


def account_name(link: Link) -> str:
    return DEFAULT_LOCAL_OWNER_LABEL if link.owner == DEFAULT_LOCAL_OWNER else link.owner


def private_sender(message: dict) -> dict | None:
    """The person who wrote this private message, or None for every other kind of chat."""
    chat, sender = message.get("chat"), message.get("from")
    if not isinstance(chat, dict) or not isinstance(sender, dict):
        return None
    if chat.get("type") != "private" or not isinstance(sender.get("id"), int) or sender.get("is_bot"):
        return None
    if chat.get("id") != sender["id"] or message.get("sender_chat") or message.get("business_connection_id"):
        return None
    return sender


def _lock_poller():
    """Hold the right to fetch messages for this data folder, or refuse.

    The app's own single-process lock does not exist on Windows.
    """
    try:
        handle = open(f"{constants.TELEGRAM_FILE}.poller", "a+b")
    except OSError:
        raise TelegramError("The Telegram settings cannot be saved.", status=500) from None
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        raise TelegramError("Another Odysseus process already runs this bot.", status=409) from None
    return handle


class TelegramService:
    def __init__(self, *, app, session_manager, auth_manager):
        self._app = app
        self._sessions = session_manager
        self._auth = auth_manager
        self._poller: asyncio.Task | None = None
        self._waiting: dict[str, deque[str]] = {}
        self._workers: dict[str, asyncio.Task] = {}
        self._replies: dict[str, deque[str]] = {}
        self._senders: dict[str, asyncio.Task] = {}
        self._lock = None
        self._slots = asyncio.Semaphore(MAX_PARALLEL_ANSWERS)
        self._change = asyncio.Lock()
        self.state = "off"
        self.error = ""

    # ---- Lifecycle ----

    async def start(self) -> None:
        """Start the loop if an administrator turned the feature on. Otherwise do nothing."""
        try:
            if not store.settings()["enabled"]:
                self.state, self.error = "off", ""
                return
            token = store.token()
        except TelegramError as error:
            self.state, self.error = "error", str(error)
            return
        if token:
            self.state, self.error = "connecting", ""
            self._poller = asyncio.create_task(self._poll(token), name="telegram-poll")

    async def stop(self) -> None:
        tasks = [task for task in (self._poller, *self._workers.values(), *self._senders.values()) if task is not None]
        self._poller = None
        for entries in (self._waiting, self._workers, self._replies, self._senders):
            entries.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self._lock is not None:
            self._lock.close()
            self._lock = None
        self.state, self.error = "off", ""

    async def configure(self, *, token: str | None = None, enabled: bool | None = None) -> None:
        """Save the administrator's settings and restart the loop with them."""
        async with self._change:
            if token:
                token = require_token(token)
                async with BotApi(token) as bot:
                    me = await bot.call("getMe")
                if not isinstance(me, dict) or not isinstance(me.get("id"), int) or not me.get("username"):
                    raise TelegramError("Telegram did not describe this bot. Try again.")
                store.save_bot(token, me["id"], me["username"])
            if enabled is not None:
                store.set_enabled(enabled)
            await self.stop()
            await self.start()

    async def remove(self) -> None:
        async with self._change:
            await self.stop()
            store.clear()

    async def unlink(self, owner: str) -> None:
        link = store.link_for(owner)
        store.remove_owner(owner)
        if link is None:
            return
        self._waiting.pop(link.telegram_id, None)
        # Taken out here: a task cancelled before its first step never cleans up after itself.
        worker = self._workers.pop(link.telegram_id, None)
        if worker is not None:
            worker.cancel()

    # ---- Accounts ----

    def owner_created(self, owner: str) -> float | None:
        return None if owner == DEFAULT_LOCAL_OWNER else self._auth.get_user_created_stamp(owner)

    def _current(self, link: Link) -> bool:
        """Whether the account behind a link is still the one that made it."""
        if link.owner == DEFAULT_LOCAL_OWNER:
            return auth_disabled()
        created = self._auth.get_user_created_stamp(link.owner)
        return created is not None and created == link.owner_created

    def linked(self, telegram_id: str) -> Link | None:
        link = store.link_of(telegram_id)
        return link if link and self._current(link) else None

    # ---- Receiving ----

    async def _poll(self, token: str) -> None:
        pause = 2.0
        async with BotApi(token) as bot:
            while not shutdown.is_shutting_down():
                try:
                    if self._lock is None:
                        self._lock = _lock_poller()
                    updates = await bot.call(
                        "getUpdates", read_timeout=constants.TELEGRAM_POLL_SECONDS + 15,
                        # The first request returns at once, to show that the bot works.
                        timeout=constants.TELEGRAM_POLL_SECONDS if self.state == "running" else 0, allowed_updates=["message"],
                        **({"offset": position} if (position := store.offset()) is not None else {}))
                    self.state, self.error, pause = "running", "", 2.0
                    for update in updates if isinstance(updates, list) else ():
                        if shutdown.is_shutting_down():
                            break
                        store.advance(int(update["update_id"]))
                        await self._receive(bot, update)
                except TelegramError as error:
                    self.state, self.error = "error", str(error)
                    logger.warning("Telegram: %s", error)
                    if error.kind == "token":
                        break
                    await asyncio.sleep(max(pause, min(error.retry_after, 300)))
                    pause = min(pause * 2, 60.0)
                except Exception as error:
                    self.state, self.error = "error", "Fetching messages failed. Trying again."
                    logger.warning("Telegram: fetching messages failed (%s)", type(error).__name__)
                    await asyncio.sleep(pause)
                    pause = min(pause * 2, 60.0)
            # Answers that are on their way still need the connection.
            await asyncio.gather(*self._workers.values(), *self._senders.values(), return_exceptions=True)

    async def _receive(self, bot: BotApi, update: dict) -> None:
        """Handle one update. A problem with one message must not stop the others."""
        message = update.get("message")
        sender = private_sender(message) if isinstance(message, dict) else None
        if sender is None:
            return
        telegram_id = str(sender["id"])
        linked = False
        try:
            linked = self.linked(telegram_id) is not None  # Before /unlink changes it.
            reply = await self._reply(bot, telegram_id, sender, message)
        except TelegramError as error:
            reply = str(error)
        except Exception as error:
            logger.warning("Telegram: handling a message failed (%s)", type(error).__name__)
            return
        if reply:
            self._reply_later(bot, telegram_id, reply, linked=linked)

    def _reply_later(self, bot: BotApi, telegram_id: str, text: str, *, linked: bool) -> None:
        """Send a direct reply without holding up the loop.

        Telegram can ask to wait before a send. Somebody who is not linked gets
        one try and one reply at a time, so they cannot slow down the others.
        """
        sending = telegram_id in self._senders
        if linked:
            if sending and len(self._replies[telegram_id]) >= MAX_REPLIES:
                return
        elif sending or len(self._senders) >= MAX_STRANGERS:
            return
        self._replies.setdefault(telegram_id, deque()).append(text)
        if not sending:
            self._senders[telegram_id] = asyncio.create_task(
                self._send_replies(bot, telegram_id, attempts=3 if linked else 1), name="telegram-reply")

    async def _send_replies(self, bot: BotApi, telegram_id: str, *, attempts: int) -> None:
        replies = self._replies[telegram_id]
        try:
            while replies:
                await self._send(bot, telegram_id, replies.popleft(), attempts=attempts)
        finally:
            # No await since the check above, so no reply can be left behind.
            if self._senders.get(telegram_id) is asyncio.current_task():
                self._senders.pop(telegram_id)
                self._replies.pop(telegram_id, None)

    async def _reply(self, bot: BotApi, telegram_id: str, sender: dict, message: dict) -> str:
        """The direct answer to a message, or nothing when a model answers it later."""
        text = str(message.get("text") or "").strip()
        command, _, argument = text.partition(" ")
        command = command.partition("@")[0].lower() if text.startswith("/") else ""
        link = self.linked(telegram_id)
        if link is None:
            if command == "/start" and argument:
                return self._link(telegram_id, sender, argument.strip())
            return NOT_LINKED if command in ("/start", "/help") else ""
        if command == "/start" and argument:
            return f'This Telegram account is already linked to "{account_name(link)}". Send /unlink first.'
        if command == "/new":
            return self._queue(bot, telegram_id, command)  # After the messages sent before it.
        if command == "/status":
            return f'Linked to "{account_name(link)}".\n{turn.describe_chat(link)}'
        if command == "/unlink":
            await self.unlink(link.owner)
            return "This Telegram account is disconnected. Your chats stay in Odysseus."
        if command:
            return HELP
        if message.get("forward_origin") or message.get("via_bot"):
            # Somebody else wrote it, and it would count as the user's own request.
            return "Forwarded messages are not read. Write it in your own words, or paste the text with your question."
        if not text:
            return "Only text messages work here."
        return self._queue(bot, telegram_id, text)

    def _link(self, telegram_id: str, sender: dict, code: str) -> str:
        name = str(sender.get("username") or sender.get("first_name") or telegram_id)[:64]
        link = store.use_code(code, telegram_id, name)
        if link is None or not self._current(link):
            return "This link is not valid any more. Make a new one in Odysseus, under Settings, Integrations."
        return (f'This Telegram account is now linked to the Odysseus account "{account_name(link)}". '
                "What you write here is answered and saved there. If that is not your account, send /unlink.\n\n" + HELP)

    # ---- Answering ----

    def _queue(self, bot: BotApi, telegram_id: str, text: str) -> str:
        waiting = self._waiting.setdefault(telegram_id, deque())
        if len(waiting) >= MAX_WAITING:
            return "Your earlier messages are still waiting. This one was not read, so send it again later."
        waiting.append(text)
        worker = self._workers.get(telegram_id)
        if worker is None or worker.done():
            self._workers[telegram_id] = asyncio.create_task(self._work(bot, telegram_id), name="telegram-answer")
        return ""

    async def _work(self, bot: BotApi, telegram_id: str) -> None:
        """Answer the waiting messages of one person, one after the other."""
        while waiting := self._waiting.get(telegram_id):
            text = waiting.popleft()
            try:
                async with self._slots:
                    link = self.linked(telegram_id)
                    if link is None:
                        break
                    answer = await self._answer(bot, link, text)
                    now = self.linked(telegram_id)
                    if now and (now.owner_created, now.linked_at) == (link.owner_created, link.linked_at):
                        await self._send(bot, telegram_id, answer)
            except Exception as error:
                # One failed message must not silence the ones after it.
                logger.warning("Telegram: a message was not answered (%s)", type(error).__name__)
        # No await since the last check. An unlinked account was already taken out.
        if self._workers.get(telegram_id) is asyncio.current_task():
            self._workers.pop(telegram_id)
            self._waiting.pop(telegram_id, None)

    async def _answer(self, bot: BotApi, link: Link, text: str) -> str:
        typing = asyncio.create_task(self._typing(bot, link.telegram_id))
        try:
            if text == "/new":
                store.set_session(link, "")
                return "Your next message starts a new chat."
            session_id = await asyncio.to_thread(turn.open_chat, self._sessions, link)
            async with asyncio.timeout(ANSWER_SECONDS):
                answer = await turn.ask(self._app, link, session_id, text)
            if shutdown.is_shutting_down():
                return "Odysseus was restarted before it finished. Send your message again if you still need it."
            return answer
        except TelegramError as error:
            return str(error)
        except TimeoutError:
            return "This took too long and was stopped. Try again, or open Odysseus."
        except Exception as error:
            logger.warning("Telegram: answering failed (%s)", type(error).__name__)
            return "Odysseus could not answer. Try again, or open Odysseus."
        finally:
            typing.cancel()

    async def _typing(self, bot: BotApi, telegram_id: str) -> None:
        while True:
            try:
                await bot.call("sendChatAction", chat_id=int(telegram_id), action="typing")
            except TelegramError:
                pass
            await asyncio.sleep(TYPING_SECONDS)

    async def _send(self, bot: BotApi, telegram_id: str, text: str, *, attempts: int = 3) -> None:
        parts = split_text(text)
        if len(parts) > MAX_PARTS:
            parts = [*parts[:MAX_PARTS - 1], "The rest of this answer is in Odysseus."]
        for part in parts:
            for attempt in range(attempts):
                try:
                    # No preview: Telegram would open an address that the model wrote.
                    await bot.call("sendMessage", chat_id=int(telegram_id), text=part,
                                   link_preview_options={"is_disabled": True})
                    break
                except TelegramError as error:
                    if error.kind not in ("wait", "network") or attempt == attempts - 1:
                        logger.warning("Telegram: an answer was not delivered (%s)", error.kind)
                        return
                    await asyncio.sleep(min(max(error.retry_after, 1), 60))
