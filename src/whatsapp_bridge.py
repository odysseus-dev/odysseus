import base64
import json
import os
import secrets
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Optional

from src.constants import DATA_DIR


class WhatsAppBridgeError(RuntimeError):
    pass


class WhatsAppBridge:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._proc: Optional[subprocess.Popen] = None
        self._log_handle = None
        self._root = Path(__file__).resolve().parent.parent
        self._bridge_dir = self._root / "whatsapp_bridge"
        self._server_path = self._bridge_dir / "server.js"
        self._data_dir = Path(DATA_DIR) / "whatsapp"
        self._port = int(os.environ.get("WHATSAPP_BRIDGE_PORT", "8790") or 8790)
        self._token_path = self._data_dir / "bridge-token"
        self._log_path = self._data_dir / "bridge.log"
        self._token = ""
        self._ensure_token()

    @property
    def port(self) -> int:
        return self._port

    def _ensure_token(self) -> None:
        self._data_dir.mkdir(parents=True, exist_ok=True)
        try:
            self._data_dir.chmod(0o700)
        except OSError:
            pass
        if self._token_path.exists():
            token = self._token_path.read_text(encoding="utf-8").strip()
            if token:
                self._token = token
                return
        token = secrets.token_hex(32)
        self._token_path.write_text(token + "\n", encoding="utf-8")
        try:
            self._token_path.chmod(0o600)
        except OSError:
            pass
        self._token = token

    def _base_url(self) -> str:
        return f"http://127.0.0.1:{self._port}"

    def _health(self, timeout: float = 1.0) -> bool:
        try:
            req = urllib.request.Request(
                self._base_url() + "/health",
                headers={"Authorization": f"Bearer {self._token}"},
            )
            with urllib.request.urlopen(req, timeout=timeout) as response:
                return 200 <= int(response.status) < 300
        except Exception:
            return False

    def _node_bin(self) -> str:
        configured = os.environ.get("WHATSAPP_NODE_BIN")
        if configured:
            return configured
        found = shutil.which("node")
        if not found:
            raise WhatsAppBridgeError("Node.js is not installed")
        return found

    def _env(self) -> dict[str, str]:
        env = os.environ.copy()
        env.update({
            "WHATSAPP_DATA_DIR": str(Path(DATA_DIR)),
            "WHATSAPP_AUTH_DIR": str(self._data_dir / "auth"),
            "WHATSAPP_DB": str(self._data_dir / "store.db"),
            "WHATSAPP_TOKEN_FILE": str(self._token_path),
            "WHATSAPP_PORT": str(self._port),
            "WHATSAPP_HOST": "127.0.0.1",
            "WHATSAPP_AUTO_CONNECT": "0",
            "NODE_NO_WARNINGS": "1",
        })
        return env

    def _start_process(self) -> None:
        if not self._server_path.exists():
            raise WhatsAppBridgeError("WhatsApp bridge is not installed")
        if self._health():
            return
        if self._proc is not None and self._proc.poll() is None:
            self._wait_ready()
            return
        if self._log_handle is None:
            self._log_path.parent.mkdir(parents=True, exist_ok=True)
            self._log_handle = open(self._log_path, "ab", buffering=0)
        self._proc = subprocess.Popen(
            [self._node_bin(), str(self._server_path)],
            cwd=str(self._bridge_dir),
            env=self._env(),
            stdout=self._log_handle,
            stderr=self._log_handle,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        self._wait_ready()

    def _wait_ready(self, timeout: float = 10.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._health(timeout=0.5):
                return
            proc = self._proc
            if proc is not None and proc.poll() is not None:
                raise WhatsAppBridgeError(
                    "WhatsApp bridge stopped during startup; check data/whatsapp/bridge.log"
                )
            time.sleep(0.2)
        raise WhatsAppBridgeError("WhatsApp bridge did not start in time")

    def _request(
        self,
        method: str,
        path: str,
        payload: Optional[dict[str, Any]] = None,
        *,
        timeout: float = 15.0,
        ensure: bool = True,
        raw: bool = False,
    ):
        with self._lock:
            if ensure:
                self._start_process()
            data = None
            headers = {"Authorization": f"Bearer {self._token}"}
            if payload is not None:
                data = json.dumps(payload).encode("utf-8")
                headers["Content-Type"] = "application/json"
            req = urllib.request.Request(
                self._base_url() + path,
                data=data,
                headers=headers,
                method=method,
            )
            try:
                with urllib.request.urlopen(req, timeout=timeout) as response:
                    body = response.read()
                    if raw:
                        return body, response.headers.get("Content-Type"), response.headers.get("Content-Disposition")
                    return json.loads(body.decode("utf-8") or "{}")
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", errors="replace")
                try:
                    message = json.loads(body).get("error") or body
                except Exception:
                    message = body
                raise WhatsAppBridgeError(str(message or f"HTTP {exc.code}")) from exc
            except urllib.error.URLError as exc:
                raise WhatsAppBridgeError(f"WhatsApp bridge is unavailable: {exc.reason}") from exc

    def _get(self, path: str, params: Optional[dict[str, Any]] = None, timeout: float = 15.0):
        if params:
            clean = {key: value for key, value in params.items() if value is not None}
            path = path + "?" + urllib.parse.urlencode(clean)
        return self._request("GET", path, timeout=timeout)

    def status(self) -> dict[str, Any]:
        return self._get("/status")

    def connect(self) -> dict[str, Any]:
        return self._request("POST", "/connect", timeout=20.0)

    def logout(self) -> dict[str, Any]:
        return self._request("POST", "/logout", timeout=20.0)

    def chats(self, limit: int = 50, offset: int = 0, search: str = "") -> dict[str, Any]:
        return self._get("/chats", {"limit": limit, "offset": offset, "search": search or None})

    def messages(self, chat_jid: str, limit: int = 100, before: Optional[int] = None) -> dict[str, Any]:
        return self._get("/messages", {"chat_jid": chat_jid, "limit": limit, "before": before})

    def search(self, query: str, limit: int = 50, offset: int = 0, chat_jid: str = "") -> dict[str, Any]:
        return self._get("/search", {
            "q": query,
            "limit": limit,
            "offset": offset,
            "chat_jid": chat_jid or None,
        })

    def media(self, message_id: str) -> tuple[bytes, str, str]:
        body, content_type, disposition = self._request(
            "GET",
            "/media?" + urllib.parse.urlencode({"message_id": message_id}),
            timeout=45.0,
            raw=True,
        )
        filename = "attachment"
        match = None
        if disposition:
            import re
            match = re.search(r'filename="([^"]+)"', disposition)
        if match:
            filename = match.group(1)
        return body, str(content_type or "application/octet-stream"), filename

    def send_text(self, chat_jid: str, text: str) -> dict[str, Any]:
        return self._request("POST", "/send", {"chat_jid": chat_jid, "text": text}, timeout=30.0)

    def send_media(
        self,
        chat_jid: str,
        content: bytes,
        filename: str,
        mimetype: str,
        caption: str = "",
        ptt: bool = False,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/send-media",
            {
                "chat_jid": chat_jid,
                "base64": base64.b64encode(content).decode("ascii"),
                "filename": filename,
                "mimetype": mimetype,
                "caption": caption,
                "ptt": ptt,
            },
            timeout=60.0,
        )

    def drafts(self, chat_jid: str = "") -> dict[str, Any]:
        return self._get("/drafts", {"chat_jid": chat_jid or None})

    def save_draft(self, chat_jid: str, text: str, draft_id: str = "") -> dict[str, Any]:
        payload = {"chat_jid": chat_jid, "text": text}
        if draft_id:
            payload["id"] = draft_id
        return self._request("POST", "/drafts", payload)

    def delete_draft(self, draft_id: str) -> dict[str, Any]:
        return self._request("DELETE", "/drafts/" + urllib.parse.quote(draft_id, safe=""))

    def stop(self) -> None:
        with self._lock:
            proc = self._proc
            self._proc = None
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()


whatsapp_bridge = WhatsAppBridge()
