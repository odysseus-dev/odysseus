"""A stand-in for Telegram's Bot API and for a model server, on one local port.

Automated tests and ``telegram_mock_app`` use it. No real bot or token is involved.
"""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

TOKEN = "123456789:" + "synthetic-test-token-not-a-real-one"
BOT = {"id": 123456789, "is_bot": True, "first_name": "Mock", "username": "odysseus_mock_bot"}
PAGE = Path(__file__).with_name("telegram_mock.html")


class TelegramMock:
    def __init__(self, port: int = 0):
        self.calls: list[tuple[str, dict]] = []
        self.sent: list[dict] = []
        self.updates: list[dict] = []
        self.failures: list[tuple[int, dict]] = []
        # One reply of the mock model per request: text, or a list of (tool name, arguments).
        self.model_replies: list = []
        self.model_requests: list[dict] = []
        self._next_update = 1000
        self._changed = threading.Condition()
        mock = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                mock._get(self)

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                mock._post(self, json.loads(body or b"{}"))

        self._server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self._server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    # ---- What a person does in Telegram ----

    def write(self, sender: int, text: str | None, *, chat: dict | None = None, **fields) -> int:
        """A message to the bot. It is private unless ``chat`` says otherwise."""
        with self._changed:
            self._next_update += 1
            message = {"message_id": self._next_update, "date": int(time.time()),
                       "from": {"id": sender, "is_bot": False, "first_name": f"Person {sender}"},
                       "chat": chat or {"id": sender, "type": "private"}, **fields}
            if text is not None:
                message["text"] = text
            self.updates.append({"update_id": self._next_update, "message": message})
            self._changed.notify_all()
            return self._next_update

    def replies(self, chat_id: int) -> list[str]:
        return [item["text"] for item in list(self.sent) if item["chat_id"] == chat_id]

    def count(self, method: str) -> int:
        return sum(1 for name, _ in list(self.calls) if name == method)

    # ---- HTTP ----

    @staticmethod
    def _answer(handler, status: int, body: bytes, kind: str = "application/json") -> None:
        try:
            handler.send_response(status)
            handler.send_header("Content-Type", kind)
            handler.send_header("Content-Length", str(len(body)))
            handler.end_headers()
            handler.wfile.write(body)
        except OSError:
            pass  # The client stopped waiting.

    def _json(self, handler, data, status: int = 200) -> None:
        self._answer(handler, status, json.dumps(data).encode())

    def _get(self, handler) -> None:
        if handler.path == "/v1/models":
            self._json(handler, {"object": "list", "data": [{"id": "mock-model", "object": "model"}]})
        elif handler.path == "/mock/messages":
            self._json(handler, {"sent": self.sent})
        elif handler.path.partition("?")[0] == "/":
            self._answer(handler, 200, PAGE.read_bytes(), "text/html; charset=utf-8")
        else:
            self._json(handler, {"ok": False}, 404)

    def _post(self, handler, body: dict) -> None:
        if handler.path == "/v1/chat/completions":
            self._complete(handler, body)
            return
        if handler.path == "/mock/write":
            self.write(int(body["from"]), str(body["text"]))
            self._json(handler, {"ok": True})
            return
        if handler.path == "/mock/model":
            self.model_replies.extend(body["replies"])
            self._json(handler, {"ok": True})
            return
        prefix, _, method = handler.path.rpartition("/")
        if prefix != f"/bot{TOKEN}":
            self._json(handler, {"ok": False, "error_code": 401, "description": f"Unauthorized {handler.path}"}, 401)
            return
        self.calls.append((method, body))
        if self.failures:
            status, answer = self.failures.pop(0)
            self._json(handler, {"ok": False, "error_code": status, **answer}, status)
        elif method == "getMe":
            self._json(handler, {"ok": True, "result": BOT})
        elif method == "getUpdates":
            self._json(handler, {"ok": True, "result": self._pending(body)})
        elif method == "sendMessage":
            self.sent.append(body)
            self._json(handler, {"ok": True, "result": {"message_id": len(self.sent)}})
        else:
            self._json(handler, {"ok": True, "result": True})

    def _pending(self, body: dict) -> list[dict]:
        offset = body.get("offset") or 0
        with self._changed:
            self.updates = [item for item in self.updates if item["update_id"] >= offset]
            self._changed.wait_for(lambda: self.updates, timeout=body.get("timeout") or 0)
            return list(self.updates)

    def _complete(self, handler, body: dict) -> None:
        """The mock model. It repeats the question unless a test gave it something to say."""
        self.model_requests.append(body)
        question = next((item["content"] for item in reversed(body["messages"]) if item["role"] == "user"), "")
        reply = self.model_replies.pop(0) if self.model_replies else f"You wrote: {str(question)[-200:]}"
        calls = None if isinstance(reply, str) else [
            {"index": number, "id": f"call_{len(self.model_requests)}_{number}", "type": "function",
             "function": {"name": name, "arguments": json.dumps(arguments)}}
            for number, (name, arguments) in enumerate(reply)]
        message = {"role": "assistant", "content": "" if calls else reply, **({"tool_calls": calls} if calls else {})}
        finish = "tool_calls" if calls else "stop"
        shared = {"id": "mock", "created": 0, "model": "mock-model"}
        if not body.get("stream"):
            self._json(handler, {**shared, "object": "chat.completion", "choices": [
                {"index": 0, "message": message, "finish_reason": finish}]})
            return
        chunks = [{**shared, "object": "chat.completion.chunk", "choices": [choice]} for choice in (
            {"index": 0, "delta": message, "finish_reason": None}, {"index": 0, "delta": {}, "finish_reason": finish})]
        stream = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n"
        self._answer(handler, 200, stream.encode(), "text/event-stream")
