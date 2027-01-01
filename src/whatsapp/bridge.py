"""The Node process that connects one user to WhatsApp.

Odysseus talks to it over stdin and stdout, so it needs no port and no token.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from concurrent.futures import Future
from concurrent.futures import TimeoutError as ReplyTimeout
from functools import lru_cache
from pathlib import Path
from typing import Callable

from src import constants
from src.whatsapp.errors import WhatsAppError

logger = logging.getLogger(__name__)

# The bridge must not see API keys and tokens of the server.
_ENVIRONMENT = (
    "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE",
    "LANG", "LC_ALL", "TZ", "NODE_OPTIONS", "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE", "SSL_CERT_DIR",
)

_ERRORS = {
    "not_connected": "WhatsApp is not connected.",
    "too_large": f"This file is larger than {constants.WHATSAPP_MAX_FILE_BYTES // (1024 * 1024)} MB.",
    "download_failed": "WhatsApp could not download this file. It may have expired.",
}


@lru_cache(maxsize=1)
def _node_version(node: str, _minute: int) -> str:
    """Open windows ask for the status every few seconds, so one answer lasts a minute."""
    try:
        return subprocess.run([node, "--version"], capture_output=True, text=True, timeout=10,
                              env=bridge_environment()).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def node_command() -> list[str]:
    """The command that starts the bridge, or a clear reason why it cannot start."""
    minimum = constants.WHATSAPP_MIN_NODE_MAJOR
    node = shutil.which("node")
    if not node:
        raise WhatsAppError(f"WhatsApp needs Node.js {minimum} or newer. It is not installed on this server.", status=503)
    version = _node_version(node, int(time.monotonic() // 60))
    major = re.match(r"v(\d+)\.", version)
    if not major:
        raise WhatsAppError(f"WhatsApp needs Node.js {minimum} or newer. Node.js does not start on this server.", status=503)
    if int(major[1]) < minimum:
        raise WhatsAppError(f"WhatsApp needs Node.js {minimum} or newer. This server has {version}.", status=503)
    folder = Path(constants.WHATSAPP_BRIDGE_DIR)
    if not (folder / "node_modules" / "@whiskeysockets" / "baileys" / "package.json").is_file():
        raise WhatsAppError("The WhatsApp packages are not installed. Run \"npm ci\" in the whatsapp_bridge folder "
                            "on the server.", status=503)
    return [node, str(folder / "main.js")]


def bridge_environment() -> dict[str, str]:
    return {name: os.environ[name] for name in _ENVIRONMENT if name in os.environ}


class BridgeProcess:
    def __init__(self, on_event: Callable[["BridgeProcess", dict], None],
                 on_exit: Callable[["BridgeProcess"], None]):
        self._on_event = on_event
        self._on_exit = on_exit
        self._lock = threading.Lock()
        self._outgoing: queue.SimpleQueue[str | None] = queue.SimpleQueue()
        self._replies: dict[int, Future] = {}
        self._sequence = 0
        self._ended = False
        try:
            self._process = subprocess.Popen(
                node_command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env=bridge_environment(), cwd=constants.WHATSAPP_BRIDGE_DIR, text=True, encoding="utf-8",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError as exc:
            raise WhatsAppError("The WhatsApp connection could not start on this server.", status=503) from exc
        # Reading never waits for writing: the bridge can fill its output pipe
        # while a large file is still on its way in.
        self._reader = threading.Thread(target=self._read, name="whatsapp-read", daemon=True)
        self._writer = threading.Thread(target=self._write, name="whatsapp-write", daemon=True)

    def start(self) -> None:
        """Begin reading, once the owner knows this process."""
        self._reader.start()
        self._writer.start()

    def _write(self) -> None:
        try:
            while (line := self._outgoing.get()) is not None:
                self._process.stdin.write(line)
                self._process.stdin.flush()
        except (OSError, ValueError):
            pass  # The process ended. The reader reports it.
        finally:
            try:
                self._process.stdin.close()
            except OSError:
                pass

    def _read(self) -> None:
        for line in self._process.stdout:
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if not isinstance(message, dict) or message.get("wa") != 1:
                continue
            if "reply" in message:
                with self._lock:
                    reply = self._replies.pop(message["reply"], None)
                if reply:
                    reply.set_result(message)
                continue
            try:
                self._on_event(self, message)
            except Exception as exc:
                # The event can hold a private message, so only its kind is logged.
                logger.error("WhatsApp event %s failed: %s", message.get("event"), type(exc).__name__)
        self._process.wait()
        self._outgoing.put(None)
        with self._lock:
            self._ended = True
            unanswered, self._replies = list(self._replies.values()), {}
        for reply in unanswered:
            reply.set_result({"ok": False, "error": "not_connected"})
        self._on_exit(self)

    def send(self, message: dict) -> None:
        self._outgoing.put(json.dumps(message) + "\n")

    def request(self, command: str, *, timeout: float = 60, **values) -> dict:
        reply = Future()
        with self._lock:
            if self._ended:
                raise WhatsAppError(_ERRORS["not_connected"], status=409)
            self._sequence += 1
            number = self._sequence
            self._replies[number] = reply
        self.send({"id": number, "command": command, **values})
        try:
            answer = reply.result(timeout)
        except ReplyTimeout as exc:
            with self._lock:
                self._replies.pop(number, None)
            raise WhatsAppError("WhatsApp did not answer in time. Check the chat before you try again.",
                                status=504) from exc
        if not answer.get("ok"):
            message = _ERRORS.get(answer.get("error"), "WhatsApp could not do this. Check the chat before you try again.")
            raise WhatsAppError(message, status=409)
        return answer.get("result") or {}

    def stop(self) -> None:
        """End the process. Closing stdin asks it to leave, then it is killed."""
        self._outgoing.put(None)
        try:
            self._process.wait(3)
        except subprocess.TimeoutExpired:
            self._process.kill()
            self._process.wait(5)
        if self._reader.is_alive() and self._reader is not threading.current_thread():
            self._reader.join(5)
